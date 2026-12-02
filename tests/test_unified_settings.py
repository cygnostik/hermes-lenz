"""A noninteractive Hermes settings write cannot mint a Lenz grant."""
import os
import subprocess
import sys
from pathlib import Path

from test_consent import RegisteredContext
from test_lenz import plugin


def test_noninteractive_config_write_cannot_grant(tmp_path, monkeypatch):
    import hermes_cli
    from hermes_cli.plugins import PluginContext, PluginManager, PluginManifest

    home = tmp_path / 'profile'
    home.mkdir()
    (home / 'config.yaml').write_text('{}')
    monkeypatch.setenv('HERMES_HOME', str(home))
    native = PluginContext(PluginManifest(name='lenz', version='1.1.4', description='fixture'), PluginManager())
    ctx = RegisteredContext()
    ctx.get_config = native.get_config
    plugin.register(ctx)
    assert ctx.commands['lenz-approval']('status', platform='local') == 'Ask every time'
    root = Path(hermes_cli.__file__).resolve().parent.parent
    env = {key: os.environ[key] for key in ('PATH', 'TMPDIR', 'LANG') if key in os.environ}
    env.update(HOME=str(home), USERPROFILE=str(home), HERMES_HOME=str(home),
               PYTHONPATH=str(root), PYTHONDONTWRITEBYTECODE='1')
    result = subprocess.run([sys.executable, '-m', 'hermes_cli.main', 'config', 'set',
                             'plugins.entries.lenz.settings.send_approval', 'Allow future Lenz requests'],
                            env=env, cwd=home, stdin=subprocess.DEVNULL,
                            capture_output=True, text=True, timeout=45)
    assert result.returncode == 0, result.stdout + result.stderr
    assert native.get_config('send_approval') == 'Allow future Lenz requests'
    assert ctx.commands['lenz-approval']('status', platform='local') == 'Ask every time'
