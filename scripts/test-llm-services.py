#!/usr/bin/env python3
"""Unit & integration tests for LLM gateway, GLM-5.3-Flash, and Qwen3.8-27B templates."""
import ast
import contextlib
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import pathlib
import sys
import tempfile
import threading
import unittest
from urllib.parse import unquote

ROOT_DIR = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR / 'templates'))

import toybox_auth
import llm_gateway
import glm53_supervisor
import qwen38_supervisor
import qwen4_supervisor
import inkling2_supervisor


def _make_auth_files(root: pathlib.Path, title_type='glm53', model_name='glm-5.3-flash-uncensored-2.51bpw'):
    import hashlib
    import secrets
    (root / 'deployment.json').write_text(json.dumps({
        'id': 'svc-test',
        'binding': 'bind-test',
        'service_type': title_type,
        'model_name': model_name,
        'variant': '2.51' if title_type == 'glm53' else 'gguf',
        'context_length': 131072,
    }), encoding='utf-8')
    salt = secrets.token_hex(16)
    iterations = 100000
    password = 'test-pass-1234'
    pw_hash = hashlib.pbkdf2_hmac('sha256', password.encode('utf-8'), bytes.fromhex(salt), iterations).hex()
    api_token = 'sk-toybox-test-secret-token-123456'
    cfg = {
        'owner': 'svc-test',
        'salt': salt,
        'iterations': iterations,
        'hash': pw_hash,
        'session_key': secrets.token_hex(32),
        'api_token_hash': hashlib.sha256(api_token.encode('utf-8')).hexdigest(),
        'revision': 1,
    }
    (root / 'web-auth.json').write_text(json.dumps(cfg), encoding='utf-8')
    return api_token, password


class MockLLMUpstreamHandler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'
    requests_log = []
    headers_log = []

    def log_message(self, fmt, *args):
        return

    def _read_json(self):
        ln = int(self.headers.get('Content-Length') or '0')
        raw = self.rfile.read(ln) if ln > 0 else b'{}'
        return json.loads(raw.decode('utf-8'))

    def _send_json(self, status, data):
        raw = json.dumps(data).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        MockLLMUpstreamHandler.requests_log.append(('GET', self.path))
        if self.path == '/':
            html = b'<html><body>Mock LLM Web UI</body></html>'
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('Content-Length', str(len(html)))
            self.end_headers()
            self.wfile.write(html)
            return
        if self.path == '/v1/models':
            self._send_json(200, {'object': 'list', 'data': [{'id': 'glm-5.3-flash-uncensored-2.51bpw'}]})
            return
        self._send_json(404, {'error': 'not found'})

    def do_POST(self):
        MockLLMUpstreamHandler.requests_log.append(('POST', self.path))
        MockLLMUpstreamHandler.headers_log.append({k.lower(): v for k, v in self.headers.items()})
        if self.path == '/v1/messages':
            # Simulate OpenAI-only engine (Maya / llama-server without native Anthropic endpoint)
            self._read_json()
            self._send_json(404, {'error': {'message': 'Not Found'}})
            return
        if self.path == '/tokenize':
            body = self._read_json()
            txt = body.get('content', '')
            self._send_json(200, {'tokens': list(range(max(1, len(txt) // 4)))})
            return
        if self.path == '/v1/chat/completions':
            body = self._read_json()
            if body.get('stream'):
                self.send_response(200)
                self.send_header('Content-Type', 'text/event-stream; charset=utf-8')
                self.send_header('Connection', 'close')
                self.end_headers()
                chunks = [
                    {'id': 'chatcmpl-1', 'choices': [{'index': 0, 'delta': {'reasoning_content': 'step1 '}, 'finish_reason': None}]},
                    {'id': 'chatcmpl-1', 'choices': [{'index': 0, 'delta': {'content': 'Hello '}, 'finish_reason': None}]},
                    {'id': 'chatcmpl-1', 'choices': [{'index': 0, 'delta': {'content': 'World!'}, 'finish_reason': 'stop'}], 'usage': {'prompt_tokens': 12, 'completion_tokens': 5}},
                ]
                for c in chunks:
                    self.wfile.write(('data: ' + json.dumps(c) + '\n\n').encode('utf-8'))
                    self.wfile.flush()
                self.wfile.write(b'data: [DONE]\n\n')
                self.wfile.flush()
                return
            self._send_json(200, {
                'id': 'chatcmpl-sync',
                'model': body.get('model', 'glm-5.3-flash-uncensored-2.51bpw'),
                'choices': [{
                    'index': 0,
                    'message': {
                        'role': 'assistant',
                        'reasoning_content': 'thinking first',
                        'content': 'Final reply',
                        'tool_calls': [{
                            'id': 'call_abc',
                            'type': 'function',
                            'function': {'name': 'lookup', 'arguments': '{"q": "colab"}'},
                        }],
                    },
                    'finish_reason': 'tool_calls',
                }],
                'usage': {'prompt_tokens': 10, 'completion_tokens': 7},
            })
            return
        self._send_json(404, {'error': 'unknown endpoint'})


class LLMGatewayTests(unittest.TestCase):
    def setUp(self):
        MockLLMUpstreamHandler.requests_log = []
        MockLLMUpstreamHandler.headers_log = []
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)
        self.api_token, self.password = _make_auth_files(self.root)

        self.upstream = ThreadingHTTPServer(('127.0.0.1', 0), MockLLMUpstreamHandler)
        self.up_port = self.upstream.server_address[1]
        self.up_thread = threading.Thread(target=self.upstream.serve_forever, daemon=True)
        self.up_thread.start()

        self.gateway = llm_gateway.create_gateway_server(
            self.root, upstream_host='127.0.0.1', upstream_port=self.up_port, listen_port=0
        )
        self.gw_port = self.gateway.server_address[1]
        self.gw_thread = threading.Thread(target=self.gateway.serve_forever, daemon=True)
        self.gw_thread.start()

    def tearDown(self):
        self.gateway.shutdown()
        self.gateway.server_close()
        self.upstream.shutdown()
        self.upstream.server_close()
        self.tmp.cleanup()

    def _req(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection('127.0.0.1', self.gw_port, timeout=10)
        hdrs = dict(headers or {})
        raw = None
        if body is not None:
            raw = body.encode('utf-8') if isinstance(body, str) else json.dumps(body).encode('utf-8')
            hdrs.setdefault('Content-Type', 'application/json')
            hdrs['Content-Length'] = str(len(raw))
        conn.request(method, path, body=raw, headers=hdrs)
        resp = conn.getresponse()
        data = resp.read()
        resp_hdrs = {k.lower(): v for k, v in resp.getheaders()}
        conn.close()
        return resp.status, resp_hdrs, data

    def _login_cookie(self):
        body = f'password={self.password}'
        status, hdrs, _ = self._req('POST', toybox_auth.LOGIN, body=body, headers={
            'Host': f'127.0.0.1:{self.gw_port}',
            'Origin': f'http://127.0.0.1:{self.gw_port}',
            'Content-Type': 'application/x-www-form-urlencoded',
        })
        self.assertEqual(status, 303)
        cookie = hdrs.get('set-cookie', '').split(';', 1)[0]
        self.assertIn(toybox_auth.COOKIE + '=', cookie)
        return cookie

    def test_status_local_only_and_forwarded_rejected(self):
        st, _, data = self._req('GET', '/_studio/status', headers={'Host': '127.0.0.1:8190'})
        self.assertEqual(st, 200)
        obj = json.loads(data.decode('utf-8'))
        self.assertTrue(obj['ok'])
        self.assertTrue(obj['upstream_healthy'])
        self.assertEqual(obj['active_requests'], 0)
        self.assertFalse(obj['busy'])

        st_fwd, _, body_fwd = self._req('GET', '/_studio/status', headers={
            'Host': '127.0.0.1:8190',
            'X-Forwarded-For': '203.0.113.5',
        })
        self.assertIn(st_fwd, (303, 401, 403))
        self.assertNotIn(b'upstream_healthy', body_fwd)

    def test_web_cookie_login_flow_and_custom_title(self):
        st, hdrs, _ = self._req('GET', '/', headers={'Host': f'127.0.0.1:{self.gw_port}'})
        self.assertEqual(st, 303)
        self.assertEqual(hdrs.get('location'), toybox_auth.LOGIN)

        st_login, _, html = self._req('GET', toybox_auth.LOGIN, headers={'Host': f'127.0.0.1:{self.gw_port}'})
        self.assertEqual(st_login, 200)
        self.assertIn(b'GLM-5.3-Flash', html)

        cookie = self._login_cookie()
        st2, _, body = self._req('GET', '/', headers={'Host': f'127.0.0.1:{self.gw_port}', 'Cookie': cookie})
        self.assertEqual(st2, 200)
        self.assertIn(b'Mock LLM Web UI', body)

    def test_openai_and_anthropic_auth_isolation(self):
        # Unauthenticated OpenAI fails with OpenAI error envelope
        st, _, data = self._req('GET', '/v1/models', headers={'Host': 'example.com'})
        self.assertEqual(st, 401)
        err = json.loads(data.decode('utf-8'))
        self.assertIn('error', err)

        # Unauthenticated Anthropic fails with Anthropic error envelope
        st_a, _, data_a = self._req('POST', '/v1/messages', body={'messages': [{'role': 'user', 'content': 'hi'}]}, headers={'Host': 'example.com'})
        self.assertEqual(st_a, 401)
        err_a = json.loads(data_a.decode('utf-8'))
        self.assertEqual(err_a.get('type'), 'error')

        # Cookie without same-origin Origin cannot POST inference
        cookie = self._login_cookie()
        st_c, _, _ = self._req('POST', '/v1/chat/completions', body={'messages': []}, headers={
            'Host': f'127.0.0.1:{self.gw_port}',
            'Cookie': cookie,
        })
        self.assertEqual(st_c, 403)

        # Valid Bearer works for OpenAI models & SSE stream
        st_m, hdrs_m, data_m = self._req('GET', '/v1/models', headers={'Authorization': f'Bearer {self.api_token}'})
        self.assertEqual(st_m, 200)
        self.assertEqual(hdrs_m.get('access-control-allow-origin'), '*')
        self.assertEqual(json.loads(data_m)['data'][0]['id'], 'glm-5.3-flash-uncensored-2.51bpw')

        st_s, hdrs_s, sse = self._req('POST', '/v1/chat/completions', body={
            'model': 'glm-5.3-flash-uncensored-2.51bpw',
            'stream': True,
            'messages': [{'role': 'user', 'content': 'hi'}],
        }, headers={'Authorization': f'Bearer {self.api_token}'})
        self.assertEqual(st_s, 200)
        self.assertIn('text/event-stream', hdrs_s.get('content-type', ''))
        self.assertIn(b'data: [DONE]', sse)

    def test_anthropic_fallback_sync_stream_and_count_tokens(self):
        # x-api-key auth + sync conversion (thinking + text + tool_use)
        st, _, data = self._req('POST', '/v1/messages', body={
            'model': 'claude-3-5-sonnet',
            'system': 'Be concise',
            'max_tokens': 256,
            'messages': [
                {'role': 'user', 'content': [{'type': 'text', 'text': 'Check status'}]},
                {'role': 'assistant', 'content': [{'type': 'tool_use', 'id': 'toolu_1', 'name': 'lookup', 'input': {'q': 'x'}}]},
                {'role': 'user', 'content': [{'type': 'tool_result', 'tool_use_id': 'toolu_1', 'content': 'ok'}]},
            ],
            'tools': [{'name': 'lookup', 'description': 'Lookup', 'input_schema': {'type': 'object'}}],
        }, headers={'x-api-key': self.api_token})
        self.assertEqual(st, 200)
        obj = json.loads(data.decode('utf-8'))
        self.assertEqual(obj['type'], 'message')
        self.assertEqual(obj['stop_reason'], 'tool_use')
        types = [b['type'] for b in obj['content']]
        self.assertEqual(types, ['thinking', 'text', 'tool_use'])
        self.assertEqual(obj['content'][2]['input'], {'q': 'colab'})

        # stream: true SSE translation
        st_s, _, sse_raw = self._req('POST', '/v1/messages', body={
            'model': 'glm-5.3',
            'stream': True,
            'messages': [{'role': 'user', 'content': 'hello'}],
        }, headers={'x-api-key': self.api_token})
        self.assertEqual(st_s, 200)
        sse_text = sse_raw.decode('utf-8')
        self.assertIn('event: message_start', sse_text)
        self.assertIn('event: content_block_delta', sse_text)
        self.assertIn('thinking_delta', sse_text)
        self.assertIn('text_delta', sse_text)
        self.assertIn('event: message_stop', sse_text)

        # /v1/messages/count_tokens
        st_ct, _, ct_raw = self._req('POST', '/v1/messages/count_tokens', body={
            'model': 'glm-5.3',
            'messages': [{'role': 'user', 'content': 'hello world from claude code'}],
        }, headers={'x-api-key': self.api_token})
        self.assertEqual(st_ct, 200)
        self.assertGreater(json.loads(ct_raw)['input_tokens'], 0)

    def test_draining_blocks_inference_and_redact_text(self):
        (self.root / 'draining').touch()
        st1, _, _ = self._req('POST', '/v1/chat/completions', body={'messages': []}, headers={'Authorization': f'Bearer {self.api_token}'})
        st2, _, _ = self._req('POST', '/v1/messages', body={'messages': []}, headers={'x-api-key': self.api_token})
        self.assertEqual(st1, 409)
        self.assertEqual(st2, 409)

    def test_browser_origin_and_proxy_headers_stripped_for_upstream(self):
        cookie = self._login_cookie()
        MockLLMUpstreamHandler.headers_log.clear()
        st, _, _ = self._req('POST', '/v1/chat/completions', body={
            'model': 'glm-5.3-flash-uncensored-2.51bpw',
            'messages': [{'role': 'user', 'content': 'hello'}],
        }, headers={
            'Host': 'toybox.1771688.xyz',
            'Origin': 'https://toybox.1771688.xyz',
            'Referer': 'https://toybox.1771688.xyz/',
            'X-Forwarded-Proto': 'https',
            'X-Forwarded-Host': 'toybox.1771688.xyz',
            'Sec-Fetch-Site': 'same-origin',
            'Cookie': cookie,
        })
        self.assertEqual(st, 200)
        self.assertEqual(len(MockLLMUpstreamHandler.headers_log), 1)
        seen = MockLLMUpstreamHandler.headers_log[0]
        for stripped in ('origin', 'referer', 'x-forwarded-host', 'x-forwarded-proto', 'sec-fetch-site', 'cookie'):
            self.assertNotIn(stripped, seen)
        self.assertEqual(seen.get('host'), f'127.0.0.1:{self.up_port}')

        redacted = llm_gateway.redact_text('Authorization sk-toybox-secret1234?api_key=abc&token=xyz')
        self.assertNotIn('sk-toybox-secret1234', redacted)
        self.assertNotIn('=abc', redacted)
        self.assertNotIn('=xyz', redacted)


class GLM53SupervisorTests(unittest.TestCase):
    def test_build_maya_config_tiers_and_context(self):
        tiers = json.loads((ROOT_DIR / 'templates' / 'glm53-lock.json').read_text(encoding='utf-8'))['tiers']

        cfg_251 = glm53_supervisor.build_maya_config('2.51', 131072, tiers=tiers)
        self.assertIn('--kv', cfg_251['args'])
        idx = cfg_251['args'].index('--kv')
        self.assertEqual(cfg_251['args'][idx + 1], 'k8v4')
        self.assertNotIn('--kv-resident', cfg_251['args'])
        self.assertIn('--glm-ram-resident', cfg_251['args'])
        self.assertIn('--spec-min-p', cfg_251['args'])
        self.assertEqual(cfg_251['args'][cfg_251['args'].index('--spec-min-p') + 1], '0.95')
        self.assertEqual(cfg_251['env']['MAYA_GLM_PCIE_SHARE'], '0.00')
        self.assertEqual(cfg_251['env']['MAYA_GLM_CPU_LANE'], '18')
        self.assertEqual(cfg_251['env']['MAYA_GLM_NGRAM_DRAFT'], '1')
        self.assertEqual(cfg_251['env']['MAYA_GLM_DSA_GRAPHS'], '1')

        cfg_305 = glm53_supervisor.build_maya_config('3.05', 262144, tiers=tiers)
        self.assertEqual(cfg_305['args'][cfg_305['args'].index('--kv') + 1], 'int8')
        self.assertEqual(cfg_305['args'][cfg_305['args'].index('--kv-resident') + 1], '20480')
        self.assertEqual(cfg_305['args'][cfg_305['args'].index('--spec-min-p') + 1], '0.90')

        cfg_405 = glm53_supervisor.build_maya_config('4.05', 131072, tiers=tiers)
        self.assertIn('MikeRoz-4.05bpw-uncensored/pack', cfg_405['pack'])
        self.assertEqual(cfg_405['model'], 'glm-5.3-flash-uncensored-4.05bpw')

    def test_is_busy_and_supervisor_loop_commands(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            orig_root, orig_drain, orig_deploying = glm53_supervisor.ROOT, glm53_supervisor.DRAIN, glm53_supervisor.DEPLOYING
            orig_state = dict(glm53_supervisor.STATE)
            orig_fetch = glm53_supervisor.fetch
            orig_deploy = glm53_supervisor.deploy
            orig_tunnel = glm53_supervisor.start_tunnel
            orig_check = glm53_supervisor.check_tunnel_url
            orig_adopt = glm53_supervisor.adopt_processes
            try:
                glm53_supervisor.ROOT = root
                glm53_supervisor.DRAIN = root / 'draining'
                glm53_supervisor.CANCEL.clear()
                glm53_supervisor.STATE.update({'stage': 'online', 'busy': False, 'health': True})
                glm53_supervisor.adopt_processes = lambda: None
                glm53_supervisor.deploy = lambda: setattr(glm53_supervisor, 'DEPLOYING', False)
                tunnel_calls = []
                glm53_supervisor.start_tunnel = lambda force_restart=False: tunnel_calls.append(force_restart)
                glm53_supervisor.check_tunnel_url = lambda: None

                glm53_supervisor.fetch = lambda url: {'ok': True, 'upstream_healthy': True, 'active_requests': 1}
                self.assertTrue(glm53_supervisor.is_busy())
                glm53_supervisor.fetch = lambda url: {'ok': True, 'upstream_healthy': True, 'active_requests': 0}
                self.assertFalse(glm53_supervisor.is_busy())

                (root / 'command.json').write_text(json.dumps({'action': 'reload_tunnel', 'nonce': 'n1'}), encoding='utf-8')
                glm53_supervisor.DEPLOYING = False
                glm53_supervisor.run_supervisor_loop(poll_interval=0.01, max_iterations=1)
                self.assertTrue(tunnel_calls and tunnel_calls[-1] is True)

                (root / 'command.json').write_text(json.dumps({'action': 'drain', 'nonce': 'n2'}), encoding='utf-8')
                glm53_supervisor.run_supervisor_loop(poll_interval=0.01, max_iterations=1)
                self.assertTrue((root / 'draining').exists())
                state_data = json.loads((root / 'state.json').read_text(encoding='utf-8'))
                self.assertEqual(state_data['stage'], 'draining')

                (root / 'command.json').write_text(json.dumps({'action': 'stop_supervisor', 'nonce': 'n3'}), encoding='utf-8')
                glm53_supervisor.run_supervisor_loop(poll_interval=0.01, max_iterations=2)
            finally:
                glm53_supervisor.ROOT = orig_root
                glm53_supervisor.DRAIN = orig_drain
                glm53_supervisor.DEPLOYING = orig_deploying
                glm53_supervisor.STATE.clear()
                glm53_supervisor.STATE.update(orig_state)
                glm53_supervisor.fetch = orig_fetch
                glm53_supervisor.deploy = orig_deploy
                glm53_supervisor.start_tunnel = orig_tunnel
                glm53_supervisor.check_tunnel_url = orig_check
                glm53_supervisor.adopt_processes = orig_adopt


class Qwen38Tests(unittest.TestCase):
    def test_plan_gguf_attempts_across_gpu_vram_tiers(self):
        # L4 ~22 GiB free at 131K: offloads partially or drops KV/MTP gracefully
        l4_attempts = qwen38_supervisor.plan_gguf_attempts(131072, cur_free_gb=21.8, weights_gb=18.2, has_mtp=True)
        self.assertGreaterEqual(len(l4_attempts), 1)
        self.assertTrue(any(kv == 'q4_0' for kv, _, _ in l4_attempts))

        # A100 ~38 GiB free at 131K: full GPU q8_0 + MTP primary
        a100_attempts = qwen38_supervisor.plan_gguf_attempts(131072, cur_free_gb=38.0, weights_gb=18.2, has_mtp=True)
        self.assertEqual(a100_attempts[0], ('q8_0', 999, True))

        # H100 ~78 GiB free at 262K: full GPU q8_0 + MTP primary
        h100_attempts = qwen38_supervisor.plan_gguf_attempts(262144, cur_free_gb=78.0, weights_gb=18.2, has_mtp=True)
        self.assertEqual(h100_attempts[0], ('q8_0', 999, True))

        # G4 ~94 GiB free at 262K: full GPU q8_0 + MTP primary
        g4_attempts = qwen38_supervisor.plan_gguf_attempts(262144, cur_free_gb=94.0, weights_gb=18.2, has_mtp=True)
        self.assertEqual(g4_attempts[0], ('q8_0', 999, True))

    def test_build_llama_server_cmd(self):
        cmd = qwen38_supervisor.build_llama_server_cmd(
            '/tmp/llama-server', '/tmp/qwen.gguf', '/tmp/mmproj.gguf', '/tmp/dflash2.gguf',
            ctx_len=131072, kv_type='q8_0', ngl=999, use_draft=True, port=8090,
        )
        for flag in (
            '--fit', 'off', '--flash-attn', 'on', '--cache-reuse', '256',
            '--jinja', '--reasoning-format', 'deepseek',
            '--model-draft', 'ngram-mod,draft-dflash2', '--spec-draft-n-max', '7',
            '--spec-ngram-mod-n-match', '12', '--spec-ngram-mod-n-min', '8', '--spec-ngram-mod-n-max', '16',
            '--mmproj',
        ):
            self.assertIn(flag, cmd)

        fallback_cmd = qwen38_supervisor.build_llama_server_cmd(
            '/tmp/llama-server', '/tmp/qwen.gguf', '/tmp/mmproj.gguf', '/tmp/dflash2.gguf',
            ctx_len=262144, kv_type='q4_0', ngl=48, use_draft=False, port=8090,
        )
        self.assertNotIn('--model-draft', fallback_cmd)
        self.assertIn('--cache-reuse', fallback_cmd)
        self.assertEqual(fallback_cmd[fallback_cmd.index('--spec-type') + 1], 'ngram-mod')

    def test_qwen_bf16_parser_and_tool_calls_without_torch(self):
        src = (ROOT_DIR / 'templates' / 'qwen_bf16_server.py').read_text(encoding='utf-8')
        tree = ast.parse(src)
        ns = {'json': json, 're': __import__('re'), 'uuid': __import__('uuid')}
        for node in tree.body:
            if (isinstance(node, ast.FunctionDef) and node.name == '_extract_tool_calls') or (
                isinstance(node, ast.ClassDef) and node.name == '_StreamParser'
            ):
                exec(compile(ast.Module(body=[node], type_ignores=[]), '<qwen_bf16>', 'exec'), ns)

        extract = ns['_extract_tool_calls']
        StreamParser = ns['_StreamParser']

        clean, calls = extract('Sure <tool_call>{"name":"read_file","arguments":{"path":"a.txt"}}</tool_call>')
        self.assertEqual(clean, 'Sure')
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]['name'], 'read_file')
        self.assertEqual(calls[0]['arguments'], {'path': 'a.txt'})

        clean2, calls2 = extract('<tool_call><function=search><parameter=limit>5</parameter><parameter=q>hi</parameter></function></tool_call>')
        self.assertEqual(clean2, '')
        self.assertEqual(calls2[0]['name'], 'search')
        self.assertEqual(calls2[0]['arguments'], {'limit': 5, 'q': 'hi'})

        parser = StreamParser(start_in_thinking=True)
        events = []
        for piece in ('plan ', 'one</thi', 'nk>\nAnswer ', 'here <tool_', 'call>{"name":"ping","arguments":{}}</tool_call>'):
            events.extend(parser.feed(piece))
        tail_events, parsed_calls = parser.finish()
        events.extend(tail_events)
        thinking = ''.join(v for k, v in events if k == 'thinking')
        text = ''.join(v for k, v in events if k == 'text')
        self.assertEqual(thinking, 'plan one')
        self.assertEqual(text, 'Answer here ')
        self.assertEqual(len(parsed_calls), 1)
        self.assertEqual(parsed_calls[0]['name'], 'ping')


class Inkling2Tests(unittest.TestCase):
    def test_build_strata_config_and_gateway_title(self):
        lock_data = json.loads((ROOT_DIR / 'templates' / 'inkling2-lock.json').read_text(encoding='utf-8'))
        self.assertEqual(lock_data['strata']['release_tag'], 'v0.2.27')
        self.assertIn('strata-control-0.1.74.4', lock_data['strata']['control']['url'])
        self.assertIn('strata-inkling-0.1.73', lock_data['strata']['engine_cuda12']['url'])
        self.assertEqual(lock_data['llama_cpp']['fallback_tag'], 'b12977')
        packs = lock_data['strata']['packs']

        cfg20 = inkling2_supervisor.build_strata_config(
            'sq20', 65536, '/content/strata_runtime/engine/strata-inkling', '/content/models/inkling2-mini-strata',
            lib_dirs=['/content/strata_runtime/engine'], packs=packs,
        )
        self.assertEqual(cfg20['arch'], 'inkling2_loop')
        self.assertEqual(cfg20['model_name'], 'inkling-2-mini-sq-20')
        self.assertEqual(cfg20['drafting'], 'dflash2')
        self.assertEqual(cfg20['api_key'], 'none')
        self.assertIn('--vision', cfg20['args'])
        self.assertIn('Inkling-2-Mini-SQv2-20.strata', cfg20['args'][cfg20['args'].index('--native') + 1])

        cfg15 = inkling2_supervisor.build_strata_config(
            'sq15', 32768, '/content/strata_runtime/engine/strata-inkling', '/content/models/inkling2-mini-strata', packs=packs,
        )
        self.assertEqual(cfg15['model_name'], 'inkling-2-mini-sq-15')
        self.assertEqual(llm_gateway._service_title({'service_type': 'inkling2'}), 'Inkling-2-Mini')

    def test_plan_gguf_attempts_and_llama_server_cmd(self):
        l4_attempts = inkling2_supervisor.plan_gguf_attempts(65536, cur_free_gb=21.8, weights_gb=18.2, has_dspark=True)
        self.assertGreaterEqual(len(l4_attempts), 1)

        a100_attempts = inkling2_supervisor.plan_gguf_attempts(65536, cur_free_gb=38.0, weights_gb=18.2, has_dspark=True)
        self.assertEqual(a100_attempts[0], ('q8_0', 999, True))

        cmd = inkling2_supervisor.build_llama_server_cmd(
            '/tmp/llama-server', '/tmp/inkling.gguf', '/tmp/mmproj.gguf', '/tmp/dspark.gguf',
            ctx_len=65536, kv_type='q8_0', ngl=999, use_dspark=True, port=8090,
        )
        for flag in (
            '--fit', 'off', '--flash-attn', 'on', '--cache-reuse', '256',
            '--model-draft', 'ngram-mod,draft-dspark', '--mmproj',
        ):
            self.assertIn(flag, cmd)

        fallback_cmd = inkling2_supervisor.build_llama_server_cmd(
            '/tmp/llama-server', '/tmp/inkling.gguf', '/tmp/mmproj.gguf', '/tmp/dspark.gguf',
            ctx_len=131072, kv_type='q4_0', ngl=36, use_dspark=False, port=8090,
        )
        self.assertNotIn('--model-draft', fallback_cmd)
        self.assertEqual(fallback_cmd[fallback_cmd.index('--spec-type') + 1], 'ngram-mod')

        src = (ROOT_DIR / 'templates' / 'inkling2_supervisor.py').read_text(encoding='utf-8')
        self.assertNotIn("'env': env", src)
        self.assertIn("'ld_library_path':", src)
        self.assertIn("os.path.realpath(downloaded)", src)

        glm_src = (ROOT_DIR / 'templates' / 'glm53_supervisor.py').read_text(encoding='utf-8')
        qwen_src = (ROOT_DIR / 'templates' / 'qwen38_supervisor.py').read_text(encoding='utf-8')
        self.assertIn("installed_meta.get('version') != LOCK.get('version')", glm_src)
        self.assertGreaterEqual(qwen_src.count("installed_meta.get('version') != LOCK.get('version')"), 2)


class Qwen4Tests(unittest.TestCase):
    def test_qwen4_lock_and_planner(self):
        lock_data = json.loads((ROOT_DIR / 'templates' / 'qwen4-lock.json').read_text(encoding='utf-8'))
        self.assertEqual(lock_data['strata']['release_tag'], 'v0.2.27')
        self.assertIn('strata-control-0.1.74.4', lock_data['strata']['control']['url'])
        self.assertIn('strata-q4-lite-0.1.74', lock_data['strata']['engine_cuda12']['url'])
        self.assertIn('strata-q4-lite-0.1.74', lock_data['strata']['engine_cuda13']['url'])
        self.assertEqual(lock_data['strata']['repo'], 'strata-engine/Qwen4-35B-A3B-Strata')
        self.assertEqual(set(lock_data['strata']['packs'].keys()), {'strata_compact', 'strata_balanced', 'strata_ultra'})
        self.assertEqual(set(lock_data['strata']['ple'].keys()), {'Q4', 'Q8'})
        self.assertEqual(lock_data['llama_cpp']['fallback_tag'], 'b12977')
        self.assertEqual(set(lock_data['gguf']['variants'].keys()), {'gguf_iq4xs', 'gguf_q4xl', 'gguf_q3xl'})
        for pitem in lock_data['strata']['packs'].values():
            self.assertEqual(len(pitem['sha256']), 64)
        for pitem in lock_data['strata']['ple'].values():
            self.assertEqual(len(pitem['sha256']), 64)
        self.assertEqual(len(lock_data['strata']['mtp']['sha256']), 64)
        self.assertEqual(len(lock_data['strata']['loop']['sha256']), 64)
        self.assertEqual(lock_data['strata']['loop']['file'], 'Qwen4-35B-A3B-Loop.safetensors')
        self.assertEqual(len(lock_data['strata']['tokenizer_files']), 4)
        for titem in lock_data['strata']['tokenizer_files']:
            self.assertEqual(len(titem['sha256']), 64)

        packs = lock_data['strata']['packs']
        self.assertEqual(qwen4_supervisor.select_ple_kind('strata_balanced', ram_gib=53.0, free_disk_gib=120.0, packs=packs), 'Q4')
        self.assertEqual(qwen4_supervisor.select_ple_kind('strata_ultra', ram_gib=83.0, free_disk_gib=120.0, packs=packs), 'Q8')
        self.assertEqual(qwen4_supervisor.select_ple_kind('strata_ultra', ram_gib=83.0, free_disk_gib=50.0, packs=packs), 'Q4')

        # L4 (21.8 GiB free) + UD-Q4_K_XL trunk (~24.0 GiB) triggers --moe-cache-mib + CPU Engram
        tight_attempts = qwen4_supervisor.plan_gguf_attempts(131072, cur_free_gb=21.8, trunk_gb=24.0, has_mtp=True)
        self.assertGreater(tight_attempts[0][2], 0)
        self.assertTrue(tight_attempts[0][3])
        self.assertFalse(tight_attempts[0][4])

        # L4 (21.8 GiB free) + UD-Q3_K_XL trunk (~19.0 GiB) fits full layers + MTP + CPU Engram
        l4_attempts = qwen4_supervisor.plan_gguf_attempts(131072, cur_free_gb=21.8, trunk_gb=19.0, has_mtp=True)
        self.assertEqual(l4_attempts[0][1:], (999, 0, True, False))

        # A100 40GB (38.8 GiB free) + UD-Q4_K_XL trunk (23.02 GiB, mmproj offloaded) @ 262K
        # must skip tight q8_0 (38.55 GiB) and go straight to safe q4_0 + Full GPU Engram.
        a100_attempts = qwen4_supervisor.plan_gguf_attempts(262144, cur_free_gb=38.8, trunk_gb=23.02, has_mtp=True)
        self.assertEqual(a100_attempts[0], ('q4_0', 999, 0, True, True))
        self.assertIn(('q8_0', 999, 0, True, False), a100_attempts)

        # G4 96GB (94.0 GiB free) + UD-Q4_K_XL (23.86 GiB) @ 1M picks Full GPU Engram + q8_0 KV + MTP
        g4_attempts = qwen4_supervisor.plan_gguf_attempts(1048576, cur_free_gb=94.0, trunk_gb=23.86, has_mtp=True)
        self.assertEqual(g4_attempts[0], ('q8_0', 999, 0, True, True))

        # Runtime tuning across L4 / A100 40GB / G4 96GB
        self.assertEqual(
            qwen4_supervisor.gguf_runtime_tuning(21.8),
            {'mtp_depth': 2, 'spec_p_min': None, 'batch_size': 2048, 'ubatch_size': 1024, 'mmproj_on_gpu': False},
        )
        self.assertEqual(
            qwen4_supervisor.gguf_runtime_tuning(38.8),
            {'mtp_depth': 3, 'spec_p_min': 0.50, 'batch_size': 2048, 'ubatch_size': 1024, 'mmproj_on_gpu': False},
        )
        self.assertEqual(
            qwen4_supervisor.gguf_runtime_tuning(94.0),
            {'mtp_depth': 3, 'spec_p_min': 0.50, 'batch_size': 4096, 'ubatch_size': 2048, 'mmproj_on_gpu': True},
        )

        cmd_gpu = qwen4_supervisor.build_llama_server_cmd(
            '/tmp/llama-server', '/tmp/qwen4.gguf', '/tmp/mmproj-BF16.gguf',
            ctx_len=1048576, kv_type='q8_0', ngl=999, moe_cache_mib=0, use_mtp=True, port=8090,
            engram_on_gpu=True, mtp_depth=3, batch_size=4096, ubatch_size=2048, spec_p_min=0.50, mmproj_on_gpu=True,
        )
        self.assertNotIn('--lazy-mode', cmd_gpu)
        self.assertNotIn('per_layer_token_embd=CPU', cmd_gpu)
        self.assertNotIn('--no-mmproj-offload', cmd_gpu)
        self.assertEqual(cmd_gpu[cmd_gpu.index('--spec-draft-n-max') + 1], '3')
        self.assertEqual(cmd_gpu[cmd_gpu.index('--spec-draft-p-min') + 1], '0.50')
        self.assertEqual(cmd_gpu[cmd_gpu.index('-b') + 1], '4096')
        self.assertEqual(cmd_gpu[cmd_gpu.index('-ub') + 1], '2048')

        cmd_a100 = qwen4_supervisor.build_llama_server_cmd(
            '/tmp/llama-server', '/tmp/qwen4.gguf', '/tmp/mmproj-BF16.gguf',
            ctx_len=262144, kv_type='q4_0', ngl=999, moe_cache_mib=0, use_mtp=True, port=8090,
            engram_on_gpu=True, mtp_depth=3, batch_size=2048, ubatch_size=1024, spec_p_min=0.50, mmproj_on_gpu=False,
        )
        self.assertIn('--no-mmproj-offload', cmd_a100)
        self.assertEqual(cmd_a100[cmd_a100.index('--spec-draft-p-min') + 1], '0.50')

        cmd = qwen4_supervisor.build_llama_server_cmd(
            '/tmp/llama-server', '/tmp/qwen4.gguf', '/tmp/mmproj-BF16.gguf',
            ctx_len=131072, kv_type='q4_0', ngl=999, moe_cache_mib=16384, use_mtp=True, port=8090,
        )
        for token in (
            '--load-mode', 'mmap', '--lazy-mode', 'on',
            '-ot', 'per_layer_token_embd=CPU',
            '--spec-type', 'draft-mtp', '--spec-draft-n-max', '2',
            '--moe-cache-mib', '16384', '--mmproj', '/tmp/mmproj-BF16.gguf',
        ):
            self.assertIn(token, cmd)

        fallback_cmd = qwen4_supervisor.build_llama_server_cmd(
            '/tmp/llama-server', '/tmp/qwen4.gguf', None,
            ctx_len=131072, kv_type='q4_0', ngl=32, moe_cache_mib=0, use_mtp=False, port=8090,
        )
        self.assertNotIn('--moe-cache-mib', fallback_cmd)
        self.assertNotIn('draft-mtp', fallback_cmd)
        self.assertEqual(fallback_cmd[fallback_cmd.index('--spec-type') + 1], 'ngram-mod')

    def test_qwen4_strata_config_and_gateway_title(self):
        packs = json.loads((ROOT_DIR / 'templates' / 'qwen4-lock.json').read_text(encoding='utf-8'))['strata']['packs']
        cfg_compact = qwen4_supervisor.build_strata_config(
            'strata_compact',
            1048576,
            '/content/strata_runtime/engine_q4_lite/strata-q4-lite',
            '/content/models/qwen4-35b-a3b-strata',
            '/content/models/qwen4-35b-a3b-strata/Qwen4-35B-A3B-PLE-Q4.gguf',
            mtp_path='/content/models/qwen4-35b-a3b-strata/Qwen4-35B-A3B-MTP.strata',
            lib_dirs=['/content/strata_runtime/engine_q4_lite'],
            packs=packs,
        )
        self.assertEqual(cfg_compact['arch'], 'qwen4exp_q4_lite')
        self.assertEqual(cfg_compact['model_name'], 'qwen4-35b-a3b-compact')
        self.assertEqual(cfg_compact['max_context'], 524288)
        self.assertEqual(cfg_compact['args'][cfg_compact['args'].index('--max-ctx') + 1], '524288')
        self.assertIn('Qwen4-35B-A3B-Compact.strata', cfg_compact['args'][cfg_compact['args'].index('--model') + 1])
        self.assertEqual(cfg_compact['args'][cfg_compact['args'].index('--kv') + 1], 'int8')
        self.assertIn('--ple-gguf', cfg_compact['args'])
        self.assertEqual(cfg_compact['qwen4_mtp_mode'], 'auto')
        self.assertTrue(cfg_compact['qwen4_mtp'].endswith('Qwen4-35B-A3B-MTP.strata'))

        cfg_ultra = qwen4_supervisor.build_strata_config(
            'strata_ultra',
            262144,
            '/content/strata_runtime/engine_q4_lite/strata-q4-lite',
            '/content/models/qwen4-35b-a3b-strata',
            '/content/models/qwen4-35b-a3b-strata/Qwen4-35B-A3B-PLE-Q8_0.gguf',
            mtp_path='/content/models/qwen4-35b-a3b-strata/Qwen4-35B-A3B-MTP.strata',
            packs=packs,
        )
        self.assertEqual(cfg_ultra['model_name'], 'qwen4-35b-a3b-ultra')
        self.assertIn('Qwen4-35B-A3B-PLE-Q8_0.gguf', cfg_ultra['args'][cfg_ultra['args'].index('--ple-gguf') + 1])

        cfg_loop = qwen4_supervisor.build_strata_config(
            'strata_balanced',
            262144,
            '/content/strata_runtime/engine_q4_lite/strata-q4-lite',
            '/content/models/qwen4-35b-a3b-strata',
            '/content/models/qwen4-35b-a3b-strata/Qwen4-35B-A3B-PLE-Q8_0.gguf',
            mtp_path='/content/models/qwen4-35b-a3b-strata/Qwen4-35B-A3B-MTP.strata',
            loop_path='/content/models/qwen4-35b-a3b-strata/Qwen4-35B-A3B-Loop.safetensors',
            packs=packs,
        )
        self.assertEqual(cfg_loop['qwen4_loop'], '/content/models/qwen4-35b-a3b-strata/Qwen4-35B-A3B-Loop.safetensors')
        self.assertNotIn('qwen4_mtp', cfg_loop)
        self.assertNotIn('qwen4_mtp_mode', cfg_loop)

        cfg_legacy = qwen4_supervisor.build_strata_config(
            'strata',
            131072,
            '/content/strata_runtime/engine_q4_lite/strata-q4-lite',
            '/content/models/qwen4-35b-a3b-strata',
            '/content/models/qwen4-35b-a3b-strata/Qwen4-35B-A3B-PLE-Q4.gguf',
            packs=packs,
        )
        self.assertEqual(cfg_legacy['model_name'], 'qwen4-35b-a3b-balanced')
        self.assertEqual(llm_gateway._service_title({'service_type': 'qwen4'}), 'Qwen4-35B-A3B')

        src = (ROOT_DIR / 'templates' / 'qwen4_supervisor.py').read_text(encoding='utf-8')
        self.assertNotIn("'env': env", src)
        self.assertIn("'ld_library_path':", src)
        self.assertIn("os.path.realpath(downloaded)", src)
        self.assertGreaterEqual(src.count("installed_meta.get('version') != LOCK.get('version')"), 2)


class CodeReviewRegressionTests(unittest.TestCase):
    def test_gateway_status_refreshes_auth_cors_dedup_and_path_hardening(self):
        self.assertFalse(llm_gateway.is_api_path('/v1/chat/completions#x'))
        self.assertFalse(llm_gateway.is_api_path('/v1//chat/completions'))
        self.assertTrue(llm_gateway.is_api_path('/v1/chat/completions/'))
        self.assertFalse(llm_gateway.is_anthropic_path('/v1/messages#x'))

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            api_tok, _ = _make_auth_files(root)

            class FakeUpstream(BaseHTTPRequestHandler):
                def log_message(self, *args):
                    pass

                def do_GET(self):
                    if self.path == '/v1/models':
                        raw = json.dumps({'object': 'list', 'data': [{'id': 'm1'}]}).encode('utf-8')
                        self.send_response(200)
                        self.send_header('Content-Type', 'application/json')
                        self.send_header('Access-Control-Allow-Origin', '*')
                        self.send_header('Content-Length', str(len(raw)))
                        self.end_headers()
                        self.wfile.write(raw)
                        return
                    if self.path == '/v1/messages':
                        self.send_response(405)
                        self.send_header('Content-Length', '0')
                        self.end_headers()
                        return
                    self.send_response(404)
                    self.end_headers()

                def do_POST(self):
                    self.send_response(500)
                    self.end_headers()

            up = ThreadingHTTPServer(('127.0.0.1', 0), FakeUpstream)
            up_port = up.server_address[1]
            threading.Thread(target=up.serve_forever, daemon=True).start()

            guard = toybox_auth.AccessGuard(root)
            st = llm_gateway.GatewayState(root, '127.0.0.1', up_port)
            gw = ThreadingHTTPServer(('127.0.0.1', 0), llm_gateway.make_handler(root, guard, st))
            gw_port = gw.server_address[1]
            threading.Thread(target=gw.serve_forever, daemon=True).start()
            try:
                auth_status = root / 'auth-status.json'
                auth_cfg_path = root / 'web-auth.json'
                auth_cfg = json.loads(auth_cfg_path.read_text(encoding='utf-8'))
                new_rev = int(auth_cfg.get('revision', 1)) + 1
                auth_cfg['revision'] = new_rev
                auth_cfg_path.write_text(json.dumps(auth_cfg), encoding='utf-8')
                if auth_status.exists():
                    auth_status.unlink()
                c1 = http.client.HTTPConnection('127.0.0.1', gw_port, timeout=5)
                c1.request('GET', '/_studio/status', headers={'Host': '127.0.0.1:8190'})
                r1 = c1.getresponse()
                body1 = json.loads(r1.read().decode('utf-8'))
                c1.close()
                self.assertEqual(r1.status, 200)
                self.assertTrue(body1['auth_ok'])
                self.assertTrue(auth_status.exists())
                self.assertEqual(json.loads(auth_status.read_text(encoding='utf-8'))['revision'], new_rev)

                # Upstream duplicate Access-Control-Allow-Origin must be stripped and replaced cleanly.
                c2 = http.client.HTTPConnection('127.0.0.1', gw_port, timeout=5)
                c2.request('GET', '/v1/models', headers={'Authorization': f'Bearer {api_tok}'})
                r2 = c2.getresponse()
                r2.read()
                acao_headers = [v for k, v in r2.getheaders() if k.lower() == 'access-control-allow-origin']
                c2.close()
                self.assertEqual(len(acao_headers), 1)

                # GET /v1/messages must return 405 rather than falling back to POST /v1/chat/completions.
                c3 = http.client.HTTPConnection('127.0.0.1', gw_port, timeout=5)
                c3.request('GET', '/v1/messages', headers={'Authorization': f'Bearer {api_tok}'})
                r3 = c3.getresponse()
                r3.read()
                c3.close()
                self.assertEqual(r3.status, 405)
            finally:
                gw.shutdown()
                gw.server_close()
                up.shutdown()
                up.server_close()

        oai = llm_gateway._anthropic_to_openai_payload({
            'model': 'm1',
            'max_tokens': 256,
            'stream': True,
            'tool_choice': {'type': 'tool', 'name': 'lookup'},
            'messages': [{'role': 'user', 'content': [{'type': 'text', 'text': 'a'}, {'type': 'text', 'text': 'b'}]}],
        }, 'm1')
        self.assertEqual(oai['stream_options'], {'include_usage': True})
        self.assertEqual(oai['messages'][0]['content'], 'a\nb')
        self.assertEqual(oai['tool_choice']['function']['name'], 'lookup')

    def test_qwen_bf16_helpers_and_supervisor_hardening(self):
        import types
        import importlib.util
        fake_torch = types.ModuleType('torch')
        fake_torch.cuda = types.SimpleNamespace(is_available=lambda: False, empty_cache=lambda: None)
        fake_pil = types.ModuleType('PIL')
        fake_pil.Image = types.SimpleNamespace(MAX_IMAGE_PIXELS=0, open=lambda *a, **kw: None)
        saved = {k: sys.modules.get(k) for k in ('torch', 'PIL', 'qwen_bf16_server')}
        sys.modules['torch'] = fake_torch
        sys.modules['PIL'] = fake_pil
        try:
            spec = importlib.util.spec_from_file_location('qwen_bf16_server', ROOT_DIR / 'templates' / 'qwen_bf16_server.py')
            qmod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(qmod)

            hf_msgs = qmod._build_hf_messages([
                {'role': 'assistant', 'content': None, 'tool_calls': [{'id': 'c1', 'type': 'function', 'function': {'name': 'fn', 'arguments': '{"k":1}'}}]},
                {'role': 'tool', 'name': 'fn', 'tool_call_id': 'c1', 'content': 'ok'},
            ])
            self.assertEqual(len(hf_msgs), 2)
            self.assertEqual(hf_msgs[0]['tool_calls'][0]['function']['arguments'], {'k': 1})
            self.assertEqual(hf_msgs[1]['tool_call_id'], 'c1')

            with self.assertRaises(ValueError):
                qmod._decode_image_src('http://127.0.0.1:8190/secret')

            parser = qmod._StreamParser(False)
            ev1 = parser.feed('<tool_call>{"name":"fn","arguments":{}}</tool_call>after')
            self.assertFalse(parser.in_tool)
            self.assertTrue(any(k == 'text' and v == 'after' for k, v in ev1))
        finally:
            for k, old in saved.items():
                if old is None:
                    sys.modules.pop(k, None)
                else:
                    sys.modules[k] = old

        for fname in ('toybox_supervisor.py', 'glm53_supervisor.py', 'qwen38_supervisor.py', 'qwen4_supervisor.py', 'inkling2_supervisor.py'):
            src = (ROOT_DIR / 'templates' / fname).read_text(encoding='utf-8')
            self.assertIn('_kill_proc_or_group', src, fname)
            self.assertIn('_should_restart_dead', src, fname)
            self.assertIn('threading.get_ident()', src, fname)
            self.assertNotIn("stdout=open(", src, fname)


if __name__ == '__main__':
    unittest.main()
