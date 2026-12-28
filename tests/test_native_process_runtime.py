import os
import socket

import pytest

from mncs_env import capabilities


@pytest.mark.skipif(not capabilities.sys.platform.startswith('linux'), reason='Linux user bus')
def test_native_runtime_is_limited_to_declared_process_tests(tmp_path, monkeypatch):
    monkeypatch.delenv('XDG_RUNTIME_DIR', raising=False)
    base = tmp_path
    root = base / str(os.geteuid())
    root.mkdir(mode=0o700)
    args = ['run-app', 'test.json', '--grant-process', 'git=git', '--', 'source']
    binding = dict(address='/tools/mncs-gen10', fixed_argv=args,
                   provenance={'kind': 'manifest-test-command'})
    resolve = capabilities._native_process_runtime
    assert resolve(binding, base=base) is None
    # AF_UNIX filenames are length limited. Bind from the fixture directory.
    monkeypatch.chdir(root)
    with socket.socket(socket.AF_UNIX) as bus:
        bus.bind('bus')
        assert resolve(binding, base=base) == str(root)
        assert resolve(dict(binding, address='other'), base=base) is None
        assert resolve(dict(binding, provenance={}), base=base) is None
        assert resolve(dict(binding, fixed_argv=['run-app', 'test.json', '--', '--grant-process']), base=base) is None
        root.chmod(0o755)
        assert resolve(binding, base=base) is None
        root.chmod(0o700)
        monkeypatch.setenv('XDG_RUNTIME_DIR', '/explicit')
        assert resolve(binding, base=base) is None
