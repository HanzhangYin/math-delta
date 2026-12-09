"""Bounded Python execution entry point run inside the bubblewrap sandbox."""
from pathlib import Path
import resource
import runpy
import sys


def _cap_rlimit(res, value):
    _, hard = resource.getrlimit(res)
    capped = value if hard == resource.RLIM_INFINITY else min(value, hard)
    resource.setrlimit(res, (capped, capped))


def main():
    if len(sys.argv) != 5:
        raise SystemExit('sandbox_runner: expected <rel_path> <cpu_sec> <mem_bytes> <fsize_bytes>')
    rel_path = sys.argv[1]
    if not rel_path or '\x00' in rel_path or Path(rel_path).is_absolute():
        raise SystemExit('sandbox_runner: invalid relative script path')
    work_root = Path('/work').resolve()
    raw_target = work_root / rel_path
    if raw_target.is_symlink():
        raise SystemExit('sandbox_runner: script symlink not permitted')
    target = raw_target.resolve()
    if not target.is_relative_to(work_root) or not target.is_file():
        raise SystemExit('sandbox_runner: script must be a regular file inside /work')

    cpu_sec = int(sys.argv[2])
    mem_bytes = int(sys.argv[3])
    fsize_bytes = int(sys.argv[4])

    _cap_rlimit(resource.RLIMIT_CPU, cpu_sec)
    _cap_rlimit(resource.RLIMIT_AS, mem_bytes)
    _cap_rlimit(resource.RLIMIT_FSIZE, fsize_bytes)
    _cap_rlimit(resource.RLIMIT_NOFILE, 64)

    sys.path.insert(0, '/work')
    if Path('/opt/py-site').is_dir():
        sys.path.append('/opt/py-site')
    sys.argv = [str(target)]
    runpy.run_path(str(target), run_name='__main__')


if __name__ == '__main__':
    main()
