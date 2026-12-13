#!/usr/bin/env python3
"""Apply the opt-in gateway to an existing clean CloudSubscribe source checkout.
No downloads, no credentials, no auto commits, no changes to existing STRM files.
"""
from __future__ import annotations
import argparse
import os
from pathlib import Path
import tempfile

HERE = Path(__file__).resolve().parent
START = '        self._sync_strm_proxy_server()\n'
STOP = '        self._stop_strm_proxy_server()\n        if not preserve_subscribe_queue'
START_PATCH = START + '''        # Local opt-in Emby front proxy (managed by the plugin lifecycle).
        try:
            from .core.api.emby_gateway import start_for
            self._emby_gateway_server = start_for(self)
        except Exception as error:
            self._emby_gateway_server = None
            logger.error(f"Emby gateway startup failed: {type(error).__name__}")
'''
STOP_PATCH = '''        gateway = getattr(self, "_emby_gateway_server", None)
        if gateway is not None:
            gateway.stop()
            self._emby_gateway_server = None
''' + STOP


def replace_one(text, old, new):
    if text.count(old) != 1:
        raise ValueError('upstream anchor changed; review required')
    return text.replace(old, new, 1)


def atomic_write(path, text):
    mode = path.stat().st_mode & 0o777 if path.exists() else 0o644
    fd, name = tempfile.mkstemp(dir=path.parent, prefix='.emby-patch-')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            f.write(text)
        os.chmod(name, mode)
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def apply(repo):
    plugin = repo / 'plugins.v2/cloudsubscribe'
    init = plugin / '__init__.py'
    target = plugin / 'core/api/emby_gateway.py'
    upstream = init.read_text(encoding='utf-8')
    module = (HERE.parents[1] / 'plugins.v2/cloudsubscribe/core/api/emby_gateway.py').read_text(encoding='utf-8')
    # Check known source anchors before writing anything.
    if START_PATCH in upstream and STOP_PATCH in upstream:
        if not target.exists() or target.read_text(encoding='utf-8') != module:
            raise ValueError('existing gateway differs; review required')
        print('ALREADY_APPLIED=YES')
        return
    if target.exists() or START_PATCH in upstream or STOP_PATCH in upstream:
        raise ValueError('partial or conflicting gateway patch; review required')
    changed = replace_one(upstream, START, START_PATCH)
    changed = replace_one(changed, STOP, STOP_PATCH)
    compile(changed, str(init), 'exec')
    compile(module, str(target), 'exec')
    atomic_write(target, module)
    try:
        atomic_write(init, changed)
    except BaseException:
        target.unlink()
        raise
    print('PATCH_APPLIED=YES')


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('repository', type=Path)
    args = parser.parse_args()
    apply(args.repository.resolve())
