"""Regression tests for MiniMax-H3-Image, Qwen-Image-2.1, and Z-Image-Turbo templates, supervisor & gateway."""
import base64
from http.server import ThreadingHTTPServer
import http.client
import io
import json
import os
import pathlib
import re
import sys
import tempfile
import threading
import unittest
import uuid

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'templates'))

from PIL import Image
import toybox_auth
import image_supervisor
import image_server


def _seed_auth(root: pathlib.Path, service_type: str, model_name: str, repo: str, engine: str):
    import hashlib
    salt = '0123456789abcdef0123456789abcdef'
    iterations = 100000
    api_tok = 'sk-toybox-image-test-token-12345'
    pw_hash = hashlib.pbkdf2_hmac('sha256', b'testpass', bytes.fromhex(salt), iterations).hex()
    api_hash = hashlib.sha256(api_tok.encode('utf-8')).hexdigest()
    (root / 'web-auth.json').write_text(json.dumps({
        'owner': 'img-test-1',
        'revision': 1,
        'salt': salt,
        'iterations': iterations,
        'hash': pw_hash,
        'session_key': 'ab' * 32,
        'api_token_hash': api_hash,
    }), encoding='utf-8')
    (root / 'deployment.json').write_text(json.dumps({
        'id': 'img-test-1',
        'binding': 'bind-1',
        'service_type': service_type,
        'model_name': model_name,
    }), encoding='utf-8')
    (root / 'lock.json').write_text(json.dumps({
        'version': '6833696d61676530303030303030303030303001',
        'service_type': service_type,
        'repo': repo,
        'engine': engine,
    }), encoding='utf-8')
    return api_tok


def _make_png_bytes(color=(255, 0, 0), size=(32, 32)):
    buf = io.BytesIO()
    Image.new('RGB', size, color=color).save(buf, format='PNG')
    return buf.getvalue()


class ImageServicesTests(unittest.TestCase):
    def test_lockfiles_and_supervisor_invariants(self):
        expected = {
            'h3image': ('6833696d61676530303030303030303030303001', 'MiniMaxAI/MiniMax-H3-Image', 27),
            'qwenimage': ('7177656e696d6167653030303030303030303001', 'Qwen/Qwen-Image-2.1', 7),
            'zimage': ('7a696d6167653030303030303030303030303001', 'Tongyi-MAI/Z-Image-Turbo', 7),
        }
        for svc, (ver, repo, file_cnt) in expected.items():
            lock_path = ROOT / 'templates' / f'{svc}-lock.json'
            lock = json.loads(lock_path.read_text(encoding='utf-8'))
            self.assertRegex(lock['version'], r'^[0-9a-f]{40}$')
            self.assertEqual(lock['version'], ver)
            self.assertEqual(lock['service_type'], svc)
            self.assertEqual(lock['repo'], repo)
            self.assertEqual(len(lock['files']), file_cnt)
            self.assertEqual(
                lock['cloudflared']['sha256'],
                '51f7c68b57ed7269164075d7e789efce5b59355982f06392deeb037d982a51fd',
            )

        sup_src = (ROOT / 'templates' / 'image_supervisor.py').read_text(encoding='utf-8')
        for marker in ('_kill_proc_or_group', '_should_restart_dead', 'threading.get_ident()', 'redact_text'):
            self.assertIn(marker, sup_src)
        self.assertNotIn('stdout=open(', sup_src)
        self.assertNotIn("'env': env", sup_src)

    def test_h3image_shared_encoder_and_assembled_dir(self):
        lock = json.loads((ROOT / 'templates' / 'h3image-lock.json').read_text(encoding='utf-8'))
        with tempfile.TemporaryDirectory() as tmp:
            mroot = pathlib.Path(tmp) / 'models'
            drive_root = pathlib.Path(tmp) / 'drive_models'
            dummy = b'x' * (80 * 1024)

            # Put transformer shards & vae in H3-Image repo dir
            h3img_repo = mroot / 'MiniMaxAI' / 'MiniMax-H3-Image'
            for i in range(1, 13):
                p = h3img_repo / f'transformer_diffusers/diffusion_pytorch_model-{i:05d}-of-00012.safetensors'
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(dummy)
            vae_p = h3img_repo / 'vae_diffusers/diffusion_pytorch_model.safetensors'
            vae_p.parent.mkdir(parents=True, exist_ok=True)
            vae_p.write_bytes(dummy)

            # Share text_encoder shards from MiniMax-H3/FL2VA (1..10 local, 11..14 on Drive)
            fl2va_local = mroot / 'MiniMaxAI' / 'MiniMax-H3' / 'FL2VA'
            for i in range(1, 11):
                p = fl2va_local / f'text_encoder/model-{i:05d}-of-00014.safetensors'
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(dummy)
            ref2va_drive = drive_root / 'MiniMaxAI' / 'MiniMax-H3' / 'Ref2VA'
            for i in range(11, 15):
                p = ref2va_drive / f'text_encoder/model-{i:05d}-of-00014.safetensors'
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(dummy)

            te1 = image_supervisor.find_existing_weight(
                'h3image',
                'MiniMaxAI/MiniMax-H3-Image',
                'text_encoder/model-00001-of-00014.safetensors',
                models_root=mroot,
                drive_roots=[drive_root],
            )
            self.assertEqual(te1, str(fl2va_local / 'text_encoder/model-00001-of-00014.safetensors'))

            te12 = image_supervisor.find_existing_weight(
                'h3image',
                'MiniMaxAI/MiniMax-H3-Image',
                'text_encoder/model-00012-of-00014.safetensors',
                models_root=mroot,
                drive_roots=[drive_root],
            )
            self.assertEqual(te12, str(ref2va_drive / 'text_encoder/model-00012-of-00014.safetensors'))

            def fake_download(repo_id, local_dir, allow_patterns):
                for marker in lock['required_config_markers']:
                    mp = pathlib.Path(local_dir) / marker
                    mp.parent.mkdir(parents=True, exist_ok=True)
                    mp.write_text('{}', encoding='utf-8')

            asm = pathlib.Path(image_supervisor.prepare_h3image_assembled_dir(
                lock, mroot, download_fn=fake_download, drive_roots=[drive_root]
            ))
            for fn in lock['files']:
                link = asm / fn
                self.assertTrue(link.is_symlink(), f'{fn} should be symlinked')
                self.assertTrue(link.exists(), f'{fn} symlink target missing')

    def test_run_h3image_inference_params_and_oom_retry(self):
        class FakeOOM(Exception):
            pass

        calls = []

        class FakeVAE:
            def __init__(self):
                self.tiling_enabled = False

            def enable_tiling(self):
                self.tiling_enabled = True

        class FakePipe:
            def __init__(self):
                self.vae = FakeVAE()

            def __call__(self, **kwargs):
                calls.append(kwargs)
                if len(calls) == 1:
                    raise FakeOOM('CUDA OOM')
                return [Image.new('RGB', (kwargs['width'], kwargs['height']), color=(0, 255, 0))]

        pipe = FakePipe()
        reclaimed = []
        img = image_server.run_h3image_inference(
            pipe,
            prompt='商业 4K 电影海报',
            width=2055,
            height=500,
            seed=42,
            ref_images=[Image.new('RGB', (64, 64)), Image.new('RGB', (64, 64))],
            oom_cls=FakeOOM,
            on_reclaim=lambda: reclaimed.append(True),
        )
        self.assertEqual(len(calls), 2)
        self.assertTrue(pipe.vae.tiling_enabled)
        self.assertEqual(reclaimed, [True])
        self.assertEqual(img.size, (2048, 512))
        for kw in calls:
            self.assertEqual(kw['output'], 'images')
            self.assertEqual(len(kw['image']), 2)
            self.assertNotIn('num_inference_steps', kw)
            self.assertNotIn('guidance_scale', kw)
            self.assertNotIn('negative_prompt', kw)

    def test_image_server_openai_and_jobs_endpoints(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            api_tok = _seed_auth(root, 'qwenimage', 'Qwen/Qwen-Image-2.1', 'Qwen/Qwen-Image-2.1', 'diffsynth_qwen_image_21')
            access = toybox_auth.AccessGuard(root, 'Qwen-Image-2.1')
            out_dir = root / 'outputs'
            out_dir.mkdir(parents=True, exist_ok=True)
            orig_outputs = image_server.OUTPUTS_DIR
            image_server.OUTPUTS_DIR = out_dir

            class FakeImageRuntime:
                service_type = 'qwenimage'
                repo = 'Qwen/Qwen-Image-2.1'
                model_loaded = True
                loading = False
                load_error = None
                load_message = 'Qwen-Image-2.1 Ready'
                mode_label = 'Qwen-Image-2.1 · BF16 在线'

                def __init__(self):
                    self.jobs_lock = threading.Lock()
                    self.jobs = {}
                    self.calls = []
                    self.active = 0

                def snapshot_active(self):
                    return self.active

                def track_api_enter(self):
                    self.active += 1

                def track_api_exit(self):
                    self.active = max(0, self.active - 1)

                def runtime_info(self):
                    return {
                        'ok': True,
                        'service_type': self.service_type,
                        'repo': self.repo,
                        'model_loaded': True,
                        'loading': False,
                        'resolutions': ['1024x1024'],
                        'default_steps': 40,
                        'supports_negative_prompt': True,
                        'supports_denoise': False,
                        'max_ref_images': 2,
                    }

                def generate(self, prompt, width, height, steps=None, n=1, seed=None, negative_prompt='', ref_images=None, denoising_strength=0.7, include_b64=True):
                    self.calls.append({
                        'prompt': prompt,
                        'width': width,
                        'height': height,
                        'steps': steps,
                        'n': n,
                        'seed': seed,
                        'refs': len(ref_images or []),
                    })
                    out = []
                    for i in range(n):
                        fname = f'qwenimage_test_{i}.png'
                        raw = _make_png_bytes(size=(32, 32))
                        (out_dir / fname).write_bytes(raw)
                        item = {'filename': fname, 'seed': 100 + i}
                        if include_b64:
                            item['b64_json'] = base64.b64encode(raw).decode('ascii')
                        out.append(item)
                    return out

                def start_job(self, params):
                    items = self.generate(
                        prompt=params['prompt'],
                        width=params['width'],
                        height=params['height'],
                        ref_images=params.get('ref_images'),
                        include_b64=False,
                    )
                    job = {
                        'id': 'jobimg1',
                        'status': 'done',
                        'elapsed': 0.5,
                        'images': [{'filename': items[0]['filename'], 'seed': items[0]['seed'], 'url': f'/v1/images/files/{items[0]["filename"]}'}],
                    }
                    self.jobs['jobimg1'] = job
                    return job

            rt = FakeImageRuntime()
            srv = ThreadingHTTPServer(('127.0.0.1', 0), image_server.make_handler(root, access, rt))
            port = srv.server_address[1]
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                # 1. Local status endpoint
                c0 = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
                c0.request('GET', '/_studio/status', headers={'Host': f'127.0.0.1:{image_server.LISTEN_PORT}'})
                r0 = c0.getresponse()
                st = json.loads(r0.read().decode('utf-8'))
                c0.close()
                self.assertEqual(r0.status, 200)
                self.assertEqual(st['service_type'], 'qwenimage')
                self.assertTrue(st['model_loaded'])

                # 2. Unauthenticated request returns 401
                c1 = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
                c1.request('GET', '/v1/models')
                r1 = c1.getresponse()
                r1.read()
                c1.close()
                self.assertEqual(r1.status, 401)

                # 3. Authenticated /v1/models
                c2 = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
                c2.request('GET', '/v1/models', headers={'Authorization': f'Bearer {api_tok}'})
                r2 = c2.getresponse()
                mdata = json.loads(r2.read().decode('utf-8'))
                c2.close()
                self.assertEqual(r2.status, 200)
                self.assertEqual(mdata['data'][0]['id'], 'Qwen/Qwen-Image-2.1')

                # 4. POST /v1/images/generations
                c3 = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
                c3.request(
                    'POST',
                    '/v1/images/generations',
                    body=json.dumps({'prompt': '赛博霓虹海报', 'size': '1344x768', 'n': 2}),
                    headers={'Authorization': f'Bearer {api_tok}', 'Content-Type': 'application/json'},
                )
                r3 = c3.getresponse()
                gdata = json.loads(r3.read().decode('utf-8'))
                c3.close()
                self.assertEqual(r3.status, 200)
                self.assertEqual(len(gdata['data']), 2)
                self.assertTrue(gdata['data'][0]['b64_json'])

                # 5. POST /v1/images/edits without image returns 400
                c4 = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
                c4.request(
                    'POST',
                    '/v1/images/edits',
                    body=json.dumps({'prompt': '修图'}),
                    headers={'Authorization': f'Bearer {api_tok}', 'Content-Type': 'application/json'},
                )
                r4 = c4.getresponse()
                r4.read()
                c4.close()
                self.assertEqual(r4.status, 400)

                # 6. POST /v1/images/edits multipart with 2 images
                png1 = _make_png_bytes((255, 0, 0))
                png2 = _make_png_bytes((0, 0, 255))
                boundary = f'----ColabImg{uuid.uuid4().hex}'
                body = (
                    f'--{boundary}\r\n'
                    'Content-Disposition: form-data; name="prompt"\r\n\r\n'
                    '把两张图融合\r\n'
                    f'--{boundary}\r\n'
                    'Content-Disposition: form-data; name="image"; filename="a.png"\r\n'
                    'Content-Type: image/png\r\n\r\n'
                ).encode('utf-8') + png1 + (
                    f'\r\n--{boundary}\r\n'
                    'Content-Disposition: form-data; name="image[]"; filename="b.png"\r\n'
                    'Content-Type: image/png\r\n\r\n'
                ).encode('utf-8') + png2 + f'\r\n--{boundary}--\r\n'.encode('utf-8')
                c5 = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
                c5.request('POST', '/v1/images/edits', body=body, headers={
                    'Authorization': f'Bearer {api_tok}',
                    'Content-Type': f'multipart/form-data; boundary={boundary}',
                })
                r5 = c5.getresponse()
                edata = json.loads(r5.read().decode('utf-8'))
                c5.close()
                self.assertEqual(r5.status, 200)
                self.assertEqual(rt.calls[-1]['refs'], 2)
                self.assertEqual(len(edata['data']), 1)

                # 7. Download generated PNG & reject path traversal
                c6 = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
                c6.request('GET', '/v1/images/files/qwenimage_test_0.png', headers={'Authorization': f'Bearer {api_tok}'})
                r6 = c6.getresponse()
                dl_bytes = r6.read()
                c6.close()
                self.assertEqual(r6.status, 200)
                self.assertTrue(dl_bytes.startswith(b'\x89PNG'))

                c7 = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
                c7.request('GET', '/v1/images/files/..%2Fweb-auth.json', headers={'Authorization': f'Bearer {api_tok}'})
                r7 = c7.getresponse()
                r7.read()
                c7.close()
                self.assertEqual(r7.status, 400)

                # 8. Async /v1/image/jobs & draining admission 409
                c8 = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
                c8.request(
                    'POST',
                    '/v1/image/jobs',
                    body=json.dumps({'prompt': '夜景街道'}),
                    headers={'Authorization': f'Bearer {api_tok}', 'Content-Type': 'application/json'},
                )
                r8 = c8.getresponse()
                jdata = json.loads(r8.read().decode('utf-8'))
                c8.close()
                self.assertEqual(r8.status, 202)
                self.assertEqual(jdata['id'], 'jobimg1')

                (root / 'draining').touch()
                c9 = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
                c9.request(
                    'POST',
                    '/v1/images/generations',
                    body=json.dumps({'prompt': 'should block'}),
                    headers={'Authorization': f'Bearer {api_tok}', 'Content-Type': 'application/json'},
                )
                r9 = c9.getresponse()
                r9.read()
                c9.close()
                self.assertEqual(r9.status, 409)
            finally:
                image_server.OUTPUTS_DIR = orig_outputs
                srv.shutdown()
                srv.server_close()

    def test_ensure_weights_and_configs_progress_reconciliation(self):
        import types
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = pathlib.Path(tmp)
            models_root = tmp_root / 'models'
            models_root.mkdir(parents=True, exist_ok=True)
            lock = {
                'version': '7a696d61676530303030303030303001',
                'service_type': 'zimage',
                'repo': 'Tongyi-MAI/Z-Image-Turbo',
                'approx_size_gb': 0.0002,  # ~214,748 B -> ~107,374 B per file (tests > and < fallback)
                'min_vram_gib': 20.0,
                'min_disk_gib': 1,
                'files': [
                    'transformer/diffusers_shard-00001.safetensors',
                    'vae/model.safetensors',
                ],
            }
            actual_sizes = {
                'transformer/diffusers_shard-00001.safetensors': 128 * 1024,  # 131,072 > 107,374
                'vae/model.safetensors': 80 * 1024,                            #  81,920 < 107,374
            }

            snapshots = []
            orig_set = image_supervisor.ProgressReporter.set

            def tracked_set(reporter_self, force=True, **fields):
                res = orig_set(reporter_self, force=force, **fields)
                snapshots.append(dict(reporter_self.value))
                return res

            def fake_aria2(repo, rel_fn, revision, dst, expected_size=0, reporter=None, cancel_event=None):
                dst = pathlib.Path(dst)
                dst.parent.mkdir(parents=True, exist_ok=True)
                sz = actual_sizes[rel_fn]
                if reporter is not None:
                    reporter.set(force=True, currentBytes=sz // 2, fileBytes=max(sz, reporter.value.get('fileBytes', 0)))
                dst.write_bytes(b'x' * sz)
                return True

            orig_attrs = {
                'ROOT': image_supervisor.ROOT,
                'PROGRESS': image_supervisor.PROGRESS,
                'CANCEL': image_supervisor.CANCEL,
                'STATE': dict(image_supervisor.STATE),
                '_probe_hf_repo_file_sizes': image_supervisor._probe_hf_repo_file_sizes,
                'preflight_vram_and_disk': image_supervisor.preflight_vram_and_disk,
                'aria2_hf_download': image_supervisor.aria2_hf_download,
                'get_models_root': image_supervisor.get_models_root,
                'get_drive_model_roots': image_supervisor.get_drive_model_roots,
            }
            orig_hf = sys.modules.get('huggingface_hub')
            try:
                image_supervisor.ProgressReporter.set = tracked_set
                image_supervisor.ROOT = tmp_root
                image_supervisor.PROGRESS = image_supervisor.ProgressReporter(tmp_root)
                image_supervisor.CANCEL = threading.Event()
                image_supervisor._probe_hf_repo_file_sizes = lambda repo, token='': {}
                image_supervisor.preflight_vram_and_disk = lambda *a, **kw: None
                image_supervisor.aria2_hf_download = fake_aria2
                image_supervisor.get_models_root = lambda: models_root
                image_supervisor.get_drive_model_roots = lambda: []
                fake_hf = types.ModuleType('huggingface_hub')
                fake_hf.snapshot_download = lambda **kw: None
                sys.modules['huggingface_hub'] = fake_hf

                image_supervisor.ensure_weights_and_configs(lock)

                self.assertTrue(snapshots)
                for snap in snapshots:
                    cf = snap.get('currentFile', '')
                    self.assertNotIn('/', cf)
                    self.assertNotIn('\\', cf)
                    self.assertLessEqual(snap.get('currentBytes', 0), snap.get('fileBytes', 0))
                    self.assertLessEqual(snap.get('completedBytes', 0), snap.get('totalBytes', 0))

                disk_prog = json.loads((tmp_root / 'progress.json').read_text(encoding='utf-8'))
                expected_total = sum(actual_sizes.values())
                self.assertEqual(disk_prog['phase'], 'download_complete')
                self.assertEqual(disk_prog['currentFile'], '')
                self.assertEqual(disk_prog['verifiedFiles'], 2)
                self.assertEqual(disk_prog['totalFiles'], 2)
                self.assertEqual(disk_prog['completedBytes'], expected_total)
                self.assertEqual(disk_prog['totalBytes'], expected_total)
                self.assertEqual(disk_prog['currentBytes'], 0)
                self.assertEqual(disk_prog['fileBytes'], 0)
                self.assertEqual(image_supervisor.PROGRESS.value['phase'], 'download_complete')
                self.assertEqual(image_supervisor.PROGRESS.value['completedBytes'], expected_total)
            finally:
                image_supervisor.ProgressReporter.set = orig_set
                for k, v in orig_attrs.items():
                    if k == 'STATE':
                        image_supervisor.STATE.clear()
                        image_supervisor.STATE.update(v)
                    else:
                        setattr(image_supervisor, k, v)
                if orig_hf is None:
                    sys.modules.pop('huggingface_hub', None)
                else:
                    sys.modules['huggingface_hub'] = orig_hf

    def test_probe_hf_repo_file_sizes_bearer_token_scope(self):
        import urllib.request
        seen = []

        class FakeResp:
            def __init__(self, payload):
                self._raw = json.dumps(payload).encode('utf-8')

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return self._raw

        def fake_urlopen(req, timeout=12):
            hdrs = {k.lower(): v for k, v in req.header_items()}
            seen.append((req.full_url, hdrs.get('authorization')))
            if req.full_url.startswith('https://huggingface.co/'):
                raise OSError('hf direct timeout')
            return FakeResp({
                'siblings': [
                    {'rfilename': 'transformer/model.safetensors', 'lfs': {'size': 4096}},
                ]
            })

        orig_urlopen = urllib.request.urlopen
        try:
            urllib.request.urlopen = fake_urlopen
            sizes = image_supervisor._probe_hf_repo_file_sizes('Qwen/Qwen-Image-2.1', token='hf_secret_123')
            self.assertEqual(sizes, {'transformer/model.safetensors': 4096})
            self.assertEqual(len(seen), 2)
            self.assertTrue(seen[0][0].startswith('https://huggingface.co/'))
            self.assertEqual(seen[0][1], 'Bearer hf_secret_123')
            self.assertTrue(seen[1][0].startswith('https://hf-mirror.com/'))
            self.assertIsNone(seen[1][1])
        finally:
            urllib.request.urlopen = orig_urlopen

    def test_preflight_vram_and_disk_guards(self):
        with tempfile.TemporaryDirectory() as tmp:
            mroot = pathlib.Path(tmp)
            lock = {
                'service_type': 'h3image',
                'repo': 'MiniMaxAI/MiniMax-H3-Image',
                'approx_size_gb': 135.0,
                'min_vram_gib': 22.0,
                'min_disk_gib': 72.0,
                'files': ['transformer/model.safetensors'],
            }
            with self.assertRaisesRegex(RuntimeError, '显存'):
                image_supervisor.preflight_vram_and_disk(
                    lock, mroot, drive_roots=[], probe_sizes={'transformer/model.safetensors': 30 * (1024**3)},
                    vram_gb=15.0, free_disk_gib=200.0, avail_ram_gb=160.0,
                )
            with self.assertRaisesRegex(RuntimeError, '可用空间'):
                image_supervisor.preflight_vram_and_disk(
                    lock, mroot, drive_roots=[], probe_sizes={'transformer/model.safetensors': 30 * (1024**3)},
                    vram_gb=24.0, free_disk_gib=10.0, avail_ram_gb=160.0,
                )
            image_supervisor.preflight_vram_and_disk(
                lock, mroot, drive_roots=[], probe_sizes={'transformer/model.safetensors': 30 * (1024**3)},
                vram_gb=24.0, free_disk_gib=90.0, avail_ram_gb=160.0,
            )

    def test_run_supervisor_loop_draining_and_load_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = pathlib.Path(tmp)
            (tmp_root / 'deployment.json').write_text(json.dumps({
                'id': 'sup-test-1',
                'binding': 'bind-1',
                'service_type': 'zimage',
                'model_name': 'Tongyi-MAI/Z-Image-Turbo',
            }), encoding='utf-8')
            (tmp_root / 'lock.json').write_text(json.dumps({
                'service_type': 'zimage',
                'repo': 'Tongyi-MAI/Z-Image-Turbo',
            }), encoding='utf-8')

            orig = {
                'ROOT': image_supervisor.ROOT,
                'DRAIN': image_supervisor.DRAIN,
                'PROGRESS': image_supervisor.PROGRESS,
                'CANCEL': image_supervisor.CANCEL,
                'PROCS': dict(image_supervisor.PROCS),
                'STATE': dict(image_supervisor.STATE),
                'adopt_processes': image_supervisor.adopt_processes,
                'gateway_status': image_supervisor.gateway_status,
                '_should_restart_dead': image_supervisor._should_restart_dead,
            }
            try:
                image_supervisor.ROOT = tmp_root
                image_supervisor.DRAIN = tmp_root / 'draining'
                image_supervisor.PROGRESS = image_supervisor.ProgressReporter(tmp_root)
                image_supervisor.CANCEL = threading.Event()
                image_supervisor.PROCS.clear()
                image_supervisor.adopt_processes = lambda: None
                image_supervisor._should_restart_dead = lambda name, proc: False

                # Case A: DRAIN exists & gateway process dead/missing -> transitions cleanly to draining (no deadlock)
                image_supervisor.DRAIN.touch()
                image_supervisor.STATE.update({'stage': 'online', 'busy': False, 'health': True, 'message': 'ok'})
                def raise_unreachable():
                    raise ConnectionRefusedError('gw down')
                image_supervisor.gateway_status = raise_unreachable
                image_supervisor.run_supervisor_loop(poll_interval=0.01, max_iterations=1, deploy_fn=None)
                self.assertEqual(image_supervisor.STATE['stage'], 'draining')
                self.assertFalse(image_supervisor.STATE['busy'])

                # Case B: gateway reports load_error -> transitions to failed & redacts sk-toybox tokens
                image_supervisor.DRAIN.unlink(missing_ok=True)
                image_supervisor.STATE.update({'stage': 'online', 'busy': False, 'health': False, 'message': 'starting'})
                image_supervisor.gateway_status = lambda: {
                    'ok': True,
                    'service_type': 'zimage',
                    'busy': False,
                    'loading': False,
                    'active_requests': 0,
                    'load_error': 'CUDA out of memory near sk-toybox-secretToken99',
                }
                image_supervisor.run_supervisor_loop(poll_interval=0.01, max_iterations=1, deploy_fn=None)
                self.assertEqual(image_supervisor.STATE['stage'], 'failed')
                self.assertIn('CUDA out of memory', image_supervisor.STATE['message'])
                self.assertIn('[REDACTED]', image_supervisor.STATE['message'])
                self.assertNotIn('sk-toybox-secretToken99', image_supervisor.STATE['message'])
            finally:
                image_supervisor.ROOT = orig['ROOT']
                image_supervisor.DRAIN = orig['DRAIN']
                image_supervisor.PROGRESS = orig['PROGRESS']
                image_supervisor.CANCEL = orig['CANCEL']
                image_supervisor.PROCS.clear()
                image_supervisor.PROCS.update(orig['PROCS'])
                image_supervisor.STATE.clear()
                image_supervisor.STATE.update(orig['STATE'])
                image_supervisor.adopt_processes = orig['adopt_processes']
                image_supervisor.gateway_status = orig['gateway_status']
                image_supervisor._should_restart_dead = orig['_should_restart_dead']

    def test_image_server_param_validation_url_security_and_fast_fail(self):
        import math
        import types

        with self.assertRaises(ValueError):
            image_server._parse_generation_params({'steps': 'abc'}, 'qwenimage')
        p_zero = image_server._parse_generation_params({'denoising_strength': 0.0, 'seed': 10**18}, 'zimage')
        self.assertAlmostEqual(p_zero['denoising_strength'], 0.15)
        self.assertGreaterEqual(p_zero['seed'], 0)
        self.assertLess(p_zero['seed'], 2**31 - 4)
        with self.assertRaises(ValueError):
            image_server._parse_generation_params({'denoising_strength': math.nan}, 'zimage')

        fake_handler = types.SimpleNamespace(headers={
            'Host': 'demo-img.trycloudflare.com',
            'X-Forwarded-Host': 'evil.attacker.example',
            'X-Forwarded-Proto': 'https',
        })
        self.assertEqual(image_server._build_public_base_url(fake_handler), 'https://demo-img.trycloudflare.com')

        rt = image_server.ImageRuntime('qwenimage', 'Qwen/Qwen-Image-2.1', {'repo': 'Qwen/Qwen-Image-2.1'})
        rt.load_error = 'Previous OOM failure'
        load_calls = []
        rt._load_pipeline = lambda: load_calls.append(1)
        with self.assertRaisesRegex(RuntimeError, 'Previous OOM failure'):
            rt.ensure_loaded(raise_on_error=True)
        self.assertEqual(load_calls, [])

    def test_image_server_http_guards_and_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            api_tok = _seed_auth(root, 'qwenimage', 'Qwen/Qwen-Image-2.1', 'Qwen/Qwen-Image-2.1', 'diffsynth_qwen_image_21')
            access = toybox_auth.AccessGuard(root, 'Qwen-Image-2.1')
            session_cookie = f"{toybox_auth.COOKIE}={access.token(access.load())}"

            class DummyRuntime:
                service_type = 'qwenimage'
                repo = 'Qwen/Qwen-Image-2.1'
                model_loaded = True
                loading = False
                load_error = None
                load_message = 'ready'
                mode_label = 'ready'

                def snapshot_active(self):
                    return 0

                def track_api_enter(self):
                    pass

                def track_api_exit(self):
                    pass

                def runtime_info(self):
                    return {'ok': True, 'service_type': self.service_type, 'repo': self.repo, 'model_loaded': True}

            srv = ThreadingHTTPServer(('127.0.0.1', 0), image_server.make_handler(root, access, DummyRuntime()))
            port = srv.server_address[1]
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                def req(method, path, body=None, headers=None):
                    c = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
                    c.request(method, path, body=body, headers=headers or {})
                    r = c.getresponse()
                    raw = r.read()
                    c.close()
                    return r.status, raw

                auth_h = {'Authorization': f'Bearer {api_tok}', 'Content-Type': 'application/json'}
                # 1. Invalid steps='abc' -> 400
                st, _ = req('POST', '/v1/images/generations', json.dumps({'prompt': 'test', 'steps': 'abc'}), auth_h)
                self.assertEqual(st, 400)
                # 2. Corrupted base64 image -> 400
                st, _ = req('POST', '/v1/images/generations', json.dumps({'prompt': 'test', 'images': ['data:image/png;base64,bm90LWEtcG5n']}), auth_h)
                self.assertEqual(st, 400)
                # 3. Wrong HTTP methods -> 405
                st, _ = req('POST', '/v1/models', '{}', auth_h)
                self.assertEqual(st, 405)
                st, _ = req('POST', '/v1/image/runtime', '{}', auth_h)
                self.assertEqual(st, 405)
                # 4. Unknown model id -> 404
                st, _ = req('GET', '/v1/models/unknown-model', headers={'Authorization': f'Bearer {api_tok}'})
                self.assertEqual(st, 404)
                # 5. Non-HTTPS forwarded proto -> 403
                st, _ = req('GET', '/v1/models', headers={'Authorization': f'Bearer {api_tok}', 'X-Forwarded-Proto': 'http'})
                self.assertEqual(st, 403)
                # 6. Cross-origin Cookie POST -> 403
                st, _ = req(
                    'POST',
                    '/v1/image/jobs',
                    json.dumps({'prompt': 'csrf'}),
                    headers={
                        'Cookie': session_cookie,
                        'Host': 'demo.trycloudflare.com',
                        'Origin': 'https://evil.example',
                        'X-Forwarded-Proto': 'https',
                        'Content-Type': 'application/json',
                    },
                )
                self.assertEqual(st, 403)
            finally:
                srv.shutdown()
                srv.server_close()


if __name__ == '__main__':
    unittest.main()
