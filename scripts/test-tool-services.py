"""Regression tests for aria2c download acceleration, Faster-Whisper server, and Real-ESRGAN upscaler server."""
import hashlib
from http.server import ThreadingHTTPServer
import http.client
import json
import os
import pathlib
import stat
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
import uuid

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'templates'))

import toybox_auth
import toybox_download
import whisper_server
import whisper_supervisor
import upscaler_server
import upscaler_supervisor


def _seed_auth(root: pathlib.Path, service_type: str, model_name: str):
    salt = '0123456789abcdef0123456789abcdef'
    iterations = 100000
    api_tok = 'sk-toybox-tool-test-token-12345'
    pw_hash = hashlib.pbkdf2_hmac('sha256', b'testpass', bytes.fromhex(salt), iterations).hex()
    api_hash = hashlib.sha256(api_tok.encode('utf-8')).hexdigest()
    (root / 'web-auth.json').write_text(json.dumps({
        'owner': 'tool-test-1',
        'revision': 1,
        'salt': salt,
        'iterations': iterations,
        'hash': pw_hash,
        'session_key': 'ab' * 32,
        'api_token_hash': api_hash,
    }), encoding='utf-8')
    (root / 'deployment.json').write_text(json.dumps({
        'id': 'tool-test-1',
        'binding': 'bind-1',
        'service_type': service_type,
        'model_name': model_name,
    }), encoding='utf-8')
    return api_tok


class Aria2AndToolServicesTests(unittest.TestCase):
    def test_aria2_download_success_and_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            tdir = pathlib.Path(tmp)
            fake_bin = tdir / 'aria2c'
            fake_bin.write_text(
                '#!/usr/bin/env python3\n'
                'import pathlib, sys\n'
                'args = sys.argv[1:]\n'
                'd = args[args.index("-d") + 1]\n'
                'o = args[args.index("-o") + 1]\n'
                'pathlib.Path(d, o).write_bytes(b"hello-aria2")\n',
                encoding='utf-8',
            )
            fake_bin.chmod(fake_bin.stat().st_mode | stat.S_IXUSR)

            dest = tdir / 'weights.bin'
            ok = toybox_download.aria2_download_file(
                'https://huggingface.co/test/repo/resolve/main/weights.bin',
                dest,
                expected_size=len(b'hello-aria2'),
                aria2_bin=str(fake_bin),
            )
            self.assertTrue(ok)
            self.assertEqual(dest.read_bytes(), b'hello-aria2')

            # Reject plain http URLs safely.
            self.assertFalse(toybox_download.aria2_download_file(
                'http://huggingface.co/test/repo/resolve/main/weights.bin',
                tdir / 'bad.bin',
                aria2_bin=str(fake_bin),
            ))

            # Non-zero exit returns False cleanly for fallback.
            fail_bin = tdir / 'aria2c_fail'
            fail_bin.write_text('#!/bin/sh\nexit 2\n', encoding='utf-8')
            fail_bin.chmod(fail_bin.stat().st_mode | stat.S_IXUSR)
            self.assertFalse(toybox_download.aria2_download_file(
                'https://huggingface.co/test/repo/resolve/main/weights.bin',
                tdir / 'fallback.bin',
                aria2_bin=str(fail_bin),
            ))

    def test_whisper_server_auth_status_and_transcription(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            api_tok = _seed_auth(root, 'whisper', 'faster-whisper-large-v3-turbo')
            access = toybox_auth.AccessGuard(root, 'Faster-Whisper')

            class FakeWhisperRuntime:
                model_name = 'large-v3-turbo'

                def snapshot_active(self):
                    return 0

                def transcribe(self, media_path, language=None, task='transcribe', vad_filter=True):
                    self.last_bytes = pathlib.Path(media_path).read_bytes()
                    segs = [{'id': 0, 'start': 0.0, 'end': 1.5, 'text': '你好世界'}]
                    return {
                        'id': 'w1',
                        'model': 'large-v3-turbo',
                        'language': language or 'zh',
                        'duration': 1.5,
                        'text': '你好世界',
                        'segments': segs,
                        'srt': whisper_server._segments_to_srt(segs),
                        'vtt': whisper_server._segments_to_vtt(segs),
                    }

            rt = FakeWhisperRuntime()
            srv = ThreadingHTTPServer(('127.0.0.1', 0), whisper_server.make_handler(root, access, rt))
            port = srv.server_address[1]
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                # 1. Local status endpoint
                c0 = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
                c0.request('GET', '/_studio/status', headers={'Host': f'127.0.0.1:{whisper_server.LISTEN_PORT}'})
                r0 = c0.getresponse()
                st = json.loads(r0.read().decode('utf-8'))
                c0.close()
                self.assertEqual(r0.status, 200)
                self.assertEqual(st['service_type'], 'whisper')
                self.assertTrue(st['auth_ok'])

                # 2. Unauthenticated API call returns 401
                c1 = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
                c1.request('GET', '/v1/models')
                r1 = c1.getresponse()
                r1.read()
                c1.close()
                self.assertEqual(r1.status, 401)

                # 3. Authenticated multipart upload to /v1/audio/transcriptions (SRT & JSON)
                boundary = f'----ColabBoundary{uuid.uuid4().hex}'
                body = (
                    f'--{boundary}\r\n'
                    'Content-Disposition: form-data; name="response_format"\r\n\r\n'
                    'srt\r\n'
                    f'--{boundary}\r\n'
                    'Content-Disposition: form-data; name="file"; filename="clip.wav"\r\n'
                    'Content-Type: audio/wav\r\n\r\n'
                ).encode('utf-8') + b'RIFF-FAKE-WAV' + f'\r\n--{boundary}--\r\n'.encode('utf-8')
                c2 = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
                c2.request('POST', '/v1/audio/transcriptions', body=body, headers={
                    'Authorization': f'Bearer {api_tok}',
                    'Content-Type': f'multipart/form-data; boundary={boundary}',
                })
                r2 = c2.getresponse()
                srt_txt = r2.read().decode('utf-8')
                c2.close()
                self.assertEqual(r2.status, 200)
                self.assertIn('00:00:00,000 --> 00:00:01,500', srt_txt)
                self.assertIn('你好世界', srt_txt)
                self.assertEqual(rt.last_bytes, b'RIFF-FAKE-WAV')
            finally:
                srv.shutdown()
                srv.server_close()

    def test_upscaler_server_auth_models_and_jobs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            api_tok = _seed_auth(root, 'upscaler', 'realesr-general-x4v3')
            access = toybox_auth.AccessGuard(root, '视频超分修复')

            out_mp4 = root / 'done.mp4'
            out_mp4.write_bytes(b'FAKE-MP4-BYTES')

            class FakeUpscalerRuntime:
                def __init__(self):
                    self.lock = threading.Lock()
                    self.jobs = {
                        'job1234': {
                            'id': 'job1234',
                            'status': 'done',
                            'frames_done': 48,
                            'elapsed': 1.2,
                            'output_file': str(out_mp4),
                        }
                    }

                def snapshot_active(self):
                    return 0

                def start_job(self, input_path, variant, target='1080p', denoise=0.5, sample_seconds=0):
                    pathlib.Path(input_path).unlink(missing_ok=True)
                    return {
                        'id': 'job1234',
                        'status': 'queued',
                        'variant': variant or 'x4v3',
                        'target': target,
                        'denoise': denoise,
                        'sample_seconds': sample_seconds,
                    }

            rt = FakeUpscalerRuntime()
            srv = ThreadingHTTPServer(('127.0.0.1', 0), upscaler_server.make_handler(root, access, rt))
            port = srv.server_address[1]
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                c0 = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
                c0.request('GET', '/_studio/status', headers={'Host': f'127.0.0.1:{upscaler_server.LISTEN_PORT}'})
                r0 = c0.getresponse()
                st = json.loads(r0.read().decode('utf-8'))
                c0.close()
                self.assertEqual(r0.status, 200)
                self.assertEqual(st['service_type'], 'upscaler')

                # Path traversal blocked, valid job download succeeds
                c_bad = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
                c_bad.request('GET', '/v1/upscale/jobs/../../etc/passwd', headers={'Authorization': f'Bearer {api_tok}'})
                r_bad = c_bad.getresponse()
                r_bad.read()
                c_bad.close()
                self.assertEqual(r_bad.status, 404)

                c_dl = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
                c_dl.request('GET', '/v1/upscale/jobs/job1234/download', headers={'Authorization': f'Bearer {api_tok}'})
                r_dl = c_dl.getresponse()
                payload = r_dl.read()
                c_dl.close()
                self.assertEqual(r_dl.status, 200)
                self.assertEqual(payload, b'FAKE-MP4-BYTES')

                # HTTP Range 206 Partial Content check
                c_rng = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
                c_rng.request('GET', '/v1/upscale/jobs/job1234/download', headers={
                    'Authorization': f'Bearer {api_tok}',
                    'Range': 'bytes=5-7',
                })
                r_rng = c_rng.getresponse()
                rng_data = r_rng.read()
                c_rng.close()
                self.assertEqual(r_rng.status, 206)
                self.assertEqual(rng_data, b'MP4')
            finally:
                srv.shutdown()
                srv.server_close()

    def test_aria2_token_not_in_argv_and_domain_strict(self):
        with tempfile.TemporaryDirectory() as tmp:
            tdir = pathlib.Path(tmp)
            argv_log = tdir / 'argv.txt'
            fake_bin = tdir / 'aria2c'
            fake_bin.write_text(
                f'#!/usr/bin/env python3\n'
                f'import pathlib, sys\n'
                f'args = sys.argv[1:]\n'
                f'pathlib.Path({str(argv_log)!r}).write_text("\\n".join(args), encoding="utf-8")\n'
                f'inp = args[args.index("--input-file") + 1]\n'
                f'content = pathlib.Path(inp).read_text(encoding="utf-8")\n'
                f'pathlib.Path(args[args.index("-d") + 1], args[args.index("-o") + 1]).write_text(content, encoding="utf-8")\n',
                encoding='utf-8',
            )
            fake_bin.chmod(fake_bin.stat().st_mode | stat.S_IXUSR)

            old_tok = os.environ.get('HF_TOKEN')
            os.environ['HF_TOKEN'] = 'hf_super_secret_token_xyz'
            try:
                dest_hf = tdir / 'hf.bin'
                self.assertTrue(toybox_download.aria2_download_file(
                    'https://huggingface.co/test/repo/resolve/main/a.bin',
                    dest_hf,
                    aria2_bin=str(fake_bin),
                ))
                self.assertNotIn('hf_super_secret_token_xyz', argv_log.read_text(encoding='utf-8'))
                self.assertIn('Authorization: Bearer hf_super_secret_token_xyz', dest_hf.read_text(encoding='utf-8'))

                dest_evil = tdir / 'evil.bin'
                self.assertTrue(toybox_download.aria2_download_file(
                    'https://huggingface.co.attacker.com/a.bin',
                    dest_evil,
                    aria2_bin=str(fake_bin),
                ))
                self.assertNotIn('hf_super_secret_token_xyz', dest_evil.read_text(encoding='utf-8'))
            finally:
                if old_tok is None:
                    os.environ.pop('HF_TOKEN', None)
                else:
                    os.environ['HF_TOKEN'] = old_tok

    def test_whisper_concurrent_status_and_rfc2231_chinese_filename(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            api_tok = _seed_auth(root, 'whisper', 'large-v3-turbo')
            access = toybox_auth.AccessGuard(root, 'Faster-Whisper')
            rt = whisper_server.WhisperRuntime('large-v3-turbo')

            entered = threading.Event()
            release = threading.Event()

            class SlowModel:
                def transcribe(self, _path, **_kw):
                    entered.set()
                    release.wait(timeout=5)
                    class Seg:
                        start = 0.0
                        end = 1.0
                        text = '中文测试'
                    class Info:
                        language = 'zh'
                        duration = 1.0
                    return [Seg()], Info()

            rt._ensure_model = lambda: SlowModel()
            srv = ThreadingHTTPServer(('127.0.0.1', 0), whisper_server.make_handler(root, access, rt))
            port = srv.server_address[1]
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                encoded_name = urllib.parse.quote('测试音频.wav')
                boundary = f'----ColabBoundary{uuid.uuid4().hex}'
                body = (
                    f'--{boundary}\r\n'
                    f"Content-Disposition: form-data; name=\"file\"; filename*=UTF-8''{encoded_name}\r\n"
                    f'Content-Type: audio/wav\r\n\r\n'
                ).encode('utf-8') + b'RIFF-CHINESE' + f'\r\n--{boundary}--\r\n'.encode('utf-8')

                res_box = {}
                def run_req():
                    c = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
                    c.request('POST', '/v1/audio/transcriptions', body=body, headers={
                        'Authorization': f'Bearer {api_tok}',
                        'Content-Type': f'multipart/form-data; boundary={boundary}',
                    })
                    r = c.getresponse()
                    res_box['status'] = r.status
                    res_box['body'] = r.read().decode('utf-8')
                    c.close()

                t = threading.Thread(target=run_req, daemon=True)
                t.start()
                self.assertTrue(entered.wait(timeout=3))

                t0 = time.monotonic()
                c_st = http.client.HTTPConnection('127.0.0.1', port, timeout=1)
                c_st.request('GET', '/_studio/status', headers={'Host': f'127.0.0.1:{whisper_server.LISTEN_PORT}'})
                r_st = c_st.getresponse()
                st_data = json.loads(r_st.read().decode('utf-8'))
                c_st.close()
                elapsed = time.monotonic() - t0
                self.assertLess(elapsed, 0.3)
                self.assertTrue(st_data['busy'])
                self.assertEqual(st_data['active_requests'], 1)

                release.set()
                t.join(timeout=5)
                self.assertEqual(res_box['status'], 200)
                self.assertIn('中文测试', res_box['body'])
            finally:
                release.set()
                srv.shutdown()
                srv.server_close()

    def test_upscaler_csrf_rfc2231_and_tmp_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            api_tok = _seed_auth(root, 'upscaler', 'realesr-general-x4v3')
            access = toybox_auth.AccessGuard(root, '视频超分修复')
            rt = upscaler_server.UpscalerRuntime('x4v3')
            srv = ThreadingHTTPServer(('127.0.0.1', 0), upscaler_server.make_handler(root, access, rt))
            port = srv.server_address[1]
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                cfg = access.load()
                cookie_val = f"{toybox_auth.COOKIE}={access.token(cfg)}"
                encoded_name = urllib.parse.quote('测试视频.mp4')
                boundary = f'----ColabBoundary{uuid.uuid4().hex}'
                bad_body = (
                    f'--{boundary}\r\n'
                    f'Content-Disposition: form-data; name="denoise"\r\n\r\nnot-a-float\r\n'
                    f'--{boundary}\r\n'
                    f"Content-Disposition: form-data; name=\"file\"; filename*=UTF-8''{encoded_name}\r\n"
                    f'Content-Type: video/mp4\r\n\r\n'
                ).encode('utf-8') + b'FAKE-VIDEO' + f'\r\n--{boundary}--\r\n'.encode('utf-8')

                # Cross-origin cookie POST must be rejected 403
                c_csrf = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
                c_csrf.request('POST', '/v1/upscale/jobs', body=bad_body, headers={
                    'Host': f'127.0.0.1:{port}',
                    'Origin': 'https://evil.example',
                    'Cookie': cookie_val,
                    'Content-Type': f'multipart/form-data; boundary={boundary}',
                })
                r_csrf = c_csrf.getresponse()
                r_csrf.read()
                c_csrf.close()
                self.assertEqual(r_csrf.status, 403)

                # Invalid denoise returns 400 and does not leak tmp_in in tempfile dir
                before_tmp = set(pathlib.Path(tempfile.gettempdir()).glob('upscale_in_*'))
                c_bad = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
                c_bad.request('POST', '/v1/upscale/jobs', body=bad_body, headers={
                    'Authorization': f'Bearer {api_tok}',
                    'Content-Type': f'multipart/form-data; boundary={boundary}',
                })
                r_bad = c_bad.getresponse()
                r_bad.read()
                c_bad.close()
                self.assertEqual(r_bad.status, 400)
                after_tmp = set(pathlib.Path(tempfile.gettempdir()).glob('upscale_in_*'))
                self.assertEqual(after_tmp - before_tmp, set())
            finally:
                srv.shutdown()
                srv.server_close()

    def test_supervisors_drain_reload_and_failsafe(self):
        for sup in (whisper_supervisor, upscaler_supervisor):
            with tempfile.TemporaryDirectory() as tmp:
                root = pathlib.Path(tmp)
                (root / 'deployment.json').write_text(json.dumps({'id': 'sup-1', 'binding': 'b-1'}), encoding='utf-8')
                (root / 'lock.json').write_text(json.dumps({'version': 'v1'}), encoding='utf-8')
                orig_root = sup.ROOT
                orig_logs = dict(sup.LOGS)
                orig_drain = sup.DRAIN
                orig_procs = dict(sup.PROCS)
                orig_state = dict(sup.STATE)
                try:
                    sup.ROOT = root
                    sup.LOGS = {k: root / f'{k}.log' for k in orig_logs}
                    sup.DRAIN = root / 'draining'
                    sup.PROCS.clear()
                    sup.CANCEL.clear()
                    sup.STATE.update({'stage': 'online', 'busy': False, 'health': True, 'url': ''})

                    # When gateway is unreachable, run_supervisor_loop sets fail-safe busy=True, health=False
                    (root / 'command.json').write_text(json.dumps({'nonce': 'n1', 'action': 'drain'}), encoding='utf-8')
                    sup.run_supervisor_loop(poll_interval=0.01, max_iterations=1, deploy_fn=None)
                    st1 = json.loads((root / 'state.json').read_text(encoding='utf-8'))
                    self.assertTrue(sup.DRAIN.exists())
                    self.assertTrue(st1['busy'])
                    self.assertFalse(st1['health'])

                    # Once gateway reports idle, stage becomes draining & heartbeat remains written without exiting
                    orig_busy = sup.is_busy
                    try:
                        sup.is_busy = lambda: False
                        sup.run_supervisor_loop(poll_interval=0.01, max_iterations=1, deploy_fn=None)
                        st2 = json.loads((root / 'state.json').read_text(encoding='utf-8'))
                        self.assertEqual(st2['stage'], 'draining')
                        self.assertFalse(st2['busy'])
                    finally:
                        sup.is_busy = orig_busy
                finally:
                    sup.ROOT = orig_root
                    sup.LOGS = orig_logs
                    sup.DRAIN = orig_drain
                    sup.PROCS.clear()
                    sup.PROCS.update(orig_procs)
                    sup.STATE.clear()
                    sup.STATE.update(orig_state)


if __name__ == '__main__':
    unittest.main()
