"""Select one physical copy of a rollout and stream compressed history."""
import pathlib
import shutil
import subprocess
import tempfile
from contextlib import contextmanager

try:
    from compression import zstd
except ImportError:  # Python 3.11-3.13 use the installed Linux zstd utility.
    zstd=None


def is_rollout(path):
    return path.name.endswith(('.jsonl','.jsonl.zst'))


def candidates(home,path):
    home,path=pathlib.Path(home),pathlib.Path(path)
    for folder in ('sessions','archived_sessions'):
        try:relative=path.relative_to(home/folder)
        except ValueError:continue
        if relative.name.endswith('.zst'):relative=relative.with_suffix('')
        return [home/root/(str(relative)+suffix)
                for root in ('sessions','archived_sessions') for suffix in ('','.zst')]
    return [path]


def discover(home):
    found=set()
    for folder in ('sessions','archived_sessions'):
        root=pathlib.Path(home)/folder
        if root.is_symlink():continue
        for path in root.rglob('*.jsonl*'):
            if is_rollout(path) and not path.is_symlink():
                selected=next((p for p in candidates(home,path) if not p.is_symlink() and p.resolve().is_relative_to(pathlib.Path(home).resolve()/p.relative_to(home).parts[0]) and p.is_file()),None)
                if selected:found.add(selected)
    return list(found)


@contextmanager
def open_compressed(path):
    if zstd is not None:
        try:
            with zstd.open(path,'rb') as stream:yield stream
        except (zstd.ZstdError,EOFError) as exc:
            raise OSError('Cannot decode compressed rollout: '+str(exc)) from exc
        return
    executable=shutil.which('zstd')
    if executable is None:raise OSError('Compressed rollouts require Python 3.14 with compression.zstd or the zstd utility')
    with tempfile.TemporaryFile() as errors:
        proc=subprocess.Popen([executable,'-dc','--',str(path)],stdout=subprocess.PIPE,stderr=errors)
        try:
            yield proc.stdout
            # A caller may stop early; close the pipe instead of draining history.
            proc.stdout.close()
            code=proc.wait()
            if code:
                errors.seek(0)
                raise OSError('Cannot decode compressed rollout: '+errors.read(300).decode(errors='replace'))
        finally:
            proc.stdout.close()
            if proc.poll() is None:proc.terminate();proc.wait()
