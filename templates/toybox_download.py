"""Pinned HF downloads with real byte counters, aria2c acceleration, and streaming hash verification."""
import hashlib, json, os, pathlib, shutil, signal, subprocess, tempfile, threading, time, urllib.parse
from studio_progress import ProgressReporter, download_tqdm

_ARIA2_INSTALL_TRIED = False


def ensure_aria2c():
    global _ARIA2_INSTALL_TRIED
    exe = shutil.which('aria2c')
    if exe:
        return exe
    if _ARIA2_INSTALL_TRIED:
        return None
    _ARIA2_INSTALL_TRIED = True
    try:
        if hasattr(os, 'geteuid') and os.geteuid() == 0 and pathlib.Path('/usr/bin/apt-get').exists():
            subprocess.run(['apt-get', 'update', '-qq'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60)
            subprocess.run(['apt-get', 'install', '-y', '-qq', 'aria2'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=90)
            return shutil.which('aria2c')
    except Exception:
        pass
    return None


def hf_resolve_url(repo, filename, revision):
    base = (os.environ.get('HF_ENDPOINT') or 'https://huggingface.co').strip().rstrip('/')
    if not base.startswith('https://'):
        base = 'https://huggingface.co'
    clean_file = urllib.parse.quote(str(filename).lstrip('/'), safe='/')
    clean_rev = urllib.parse.quote(str(revision), safe='')
    return f'{base}/{repo}/resolve/{clean_rev}/{clean_file}'


def _is_hf_host(netloc_or_host):
    host = (netloc_or_host or '').split(':', 1)[0].strip().lower()
    return host == 'huggingface.co' or host.endswith('.huggingface.co')


def aria2_download_file(url, dest_path, expected_size=0, reporter=None, cancel_event=None, aria2_bin=None):
    if os.environ.get('COLABSTUDIO_NO_ARIA2') == '1':
        return False
    u = urllib.parse.urlsplit(str(url or ''))
    if u.scheme != 'https' or not u.hostname:
        return False
    exe = aria2_bin or ensure_aria2c()
    if not exe:
        return False

    dest = pathlib.Path(dest_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp_name = f'{dest.name}.aria2tmp'
    tmp_path = dest.parent / tmp_name
    ctrl_path = dest.parent / (tmp_name + '.aria2')
    tmp_path.unlink(missing_ok=True)
    ctrl_path.unlink(missing_ok=True)

    cmd = [
        str(exe),
        '-x', '16',
        '-s', '16',
        '-k', '1M',
        '--file-allocation=none',
        '--allow-overwrite=true',
        '--auto-file-renaming=false',
        '--max-tries=3',
        '--retry-wait=2',
        '--timeout=60',
        '--connect-timeout=15',
        '--console-log-level=warn',
        '--summary-interval=0',
        '-d', str(dest.parent),
        '-o', tmp_name,
    ]
    inp_path = None
    hf_tok = (os.environ.get('HF_TOKEN') or '').strip()
    lines = [str(url)]
    if hf_tok and _is_hf_host(u.hostname):
        lines.append(f'  header=Authorization: Bearer {hf_tok}')
    fd, raw_inp = tempfile.mkstemp(prefix='aria2_in_', suffix='.txt', dir=str(dest.parent))
    try:
        os.chmod(raw_inp, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as fp:
            fp.write('\n'.join(lines) + '\n')
        inp_path = pathlib.Path(raw_inp)
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        pathlib.Path(raw_inp).unlink(missing_ok=True)
        return False
    cmd.extend(['--input-file', str(inp_path)])

    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        while True:
            if cancel_event is not None and cancel_event.is_set():
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                    proc.wait(timeout=3)
                except Exception:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                        proc.wait(timeout=3)
                    except Exception:
                        pass
                raise RuntimeError('Cancelled during download')
            rc = proc.poll()
            if reporter is not None and tmp_path.exists():
                try:
                    st = tmp_path.stat()
                    alloc_bytes = int(getattr(st, 'st_blocks', 0) or 0) * 512
                    sz = min(alloc_bytes, st.st_size) if alloc_bytes > 0 else st.st_size
                    if expected_size > 0:
                        sz = min(sz, expected_size)
                    reporter.advance(sz)
                except OSError:
                    pass
            if rc is not None:
                break
            time.sleep(0.25)
        if rc != 0 or not tmp_path.is_file():
            return False
        if expected_size > 0 and tmp_path.stat().st_size != expected_size:
            return False
        tmp_path.replace(dest)
        return True
    finally:
        if proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
                proc.wait(timeout=2)
            except Exception:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                    proc.wait(timeout=2)
                except Exception:
                    pass
        if inp_path is not None:
            inp_path.unlink(missing_ok=True)
        ctrl_path.unlink(missing_ok=True)
        tmp_path.unlink(missing_ok=True)


def aria2_hf_download(repo, filename, revision, dest_path, expected_size=0, reporter=None, cancel_event=None):
    url = hf_resolve_url(repo, filename, revision)
    return aria2_download_file(url, dest_path, expected_size=expected_size, reporter=reporter, cancel_event=cancel_event)


def download_models(root, downloader, tqdm_base, cancel_event=None):
    root=pathlib.Path(root)
    lock=json.loads((root/'lock.json').read_text())
    files=lock['models']
    reporter=ProgressReporter(root,len(files),sum(f['size'] for f in files))
    completed=0
    use_aria2 = str(getattr(downloader, '__module__', '') or '').startswith('huggingface_hub')
    try:
        for index,f in enumerate(files,1):
            if cancel_event is not None and cancel_event.is_set():
                raise RuntimeError('Cancelled during download')
            target=root/'ComfyUI/models'/f['folder']/pathlib.Path(f['file']).name
            target.parent.mkdir(parents=True,exist_ok=True)
            reporter.begin_file(index,target.name,f['size'],completed)
            print('MODEL',index,len(files),target.name,flush=True)
            if not (target.is_file() and target.stat().st_size == f['size']):
                ok_fast = False
                if use_aria2:
                    ok_fast = aria2_hf_download(f['repo'], f['file'], f['revision'], target, expected_size=f['size'], reporter=reporter, cancel_event=cancel_event)
                if not ok_fast:
                    got=downloader(f['repo'],f['file'],revision=f['revision'],local_dir=str(root/'hf'),tqdm_class=download_tqdm(tqdm_base,reporter,cancel_event=cancel_event))
                    shutil.move(str(got),target)
            if not target.is_file() or target.stat().st_size!=f['size']:
                target.unlink(missing_ok=True)
                raise RuntimeError('Model size mismatch')
            reporter.set(phase='verifying',currentBytes=0,speedBytes=0,etaSeconds=None)
            reporter.reset_sample(0)
            h=hashlib.sha256();count=0
            with target.open('rb') as fd:
                for block in iter(lambda:fd.read(4*1024*1024),b''):
                    if cancel_event is not None and cancel_event.is_set():
                        raise RuntimeError('Cancelled during verification')
                    h.update(block);count+=len(block);reporter.advance(count)
            if f.get('sha256') and h.hexdigest()!=f['sha256']:
                target.unlink(missing_ok=True)
                raise RuntimeError('Model checksum mismatch')
            completed+=f['size']
            reporter.set(currentBytes=f['size'],completedBytes=completed,verifiedFiles=index,speedBytes=0,etaSeconds=None)
        reporter.set(phase='guides',currentFile='',currentBytes=0,fileBytes=0)
        guides=root/'minimax-h3-colab/toybox/guides';guides.mkdir(exist_ok=True)
        for name in ['VIDEO_PROMPT_WRITING_GUIDE_ref_en.md','VIDEO_PROMPT_WRITING_GUIDE_base_en.md']:
            shutil.copy(downloader('MiniMaxAI/MiniMax-H3','docs/'+name,revision=lock['guidesRevision'],local_dir=str(root/'hf')),guides/name)
        reporter.set(phase='download_complete',speedBytes=0,etaSeconds=None)
    except Exception:
        reporter.set(phase='error',speedBytes=0,etaSeconds=None)
        raise

if __name__=='__main__':
    from huggingface_hub import hf_hub_download
    from tqdm.auto import tqdm
    _cancel = threading.Event()
    def _on_term(_signum, _frame):
        _cancel.set()
    signal.signal(signal.SIGTERM, _on_term)
    signal.signal(signal.SIGINT, _on_term)
    download_models(pathlib.Path(__file__).resolve().parent,hf_hub_download,tqdm,cancel_event=_cancel)
