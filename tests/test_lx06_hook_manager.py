"""LX06 hook 管理器的离线单测（假 SSH runner，不触真机）。"""
import hashlib
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.services.lx06_hook_manager import HookManagerError, Lx06HookManager  # noqa: E402

ASSETS = Path(__file__).resolve().parents[1] / "assets"
EXPECT_MIXER = hashlib.md5((ASSETS / "inject-mixer.so").read_bytes()).hexdigest()
EXPECT_ISOLATE = hashlib.md5((ASSETS / "aivs-isolate.so").read_bytes()).hexdigest()


def probe_lines(hooked=False, isolated=False, fw="1.94.13",
                engine_pid=100, aivs_pid=200, relay_tcp=1):
    vals = {
        "fw": fw, "model": "LX06", "anchor": "1", "aivs_anchor": "1",
        "engine_md5": "d58e9020326678d69fb8b6fb1a559228",
        "asound_md5": "4724c9aa2393f792e91218931c272ea1",
        "aivs_md5": "6eadf7cc6f2b0ee1969b554cd076ae22",
        "aivs_sdk_md5": "7e3ece5e554e9abf81dade4ee4f902d3",
        "libc": "2.25", "snd_sym": "1",
        "engine_pid": str(engine_pid), "aivs_pid": str(aivs_pid),
        "bind": "1" if hooked else "0",
        "aivs_bind": "1" if isolated else "0",
        "relay_tcp": str(relay_tcp),
        "env_ld_preload": "/tmp/inject_mixer.so" if hooked else "",
        "aivs_env_ld_preload": "/tmp/aivs_isolate.so" if isolated else "",
        "env_inject_tcp": "127.0.0.1:9093" if hooked else "",
        "env_inject_raw": "1" if hooked else "",
        "env_inject_mask": "7" if hooked else "",
        "env_inject_gain": "255" if hooked else "",
        "env_inject_log": "/tmp/inject_mixer.log" if hooked else "",
        "inject_line": "1" if hooked else "0",
        "isolate_line": "1" if isolated else "0",
        "tmp_so_md5": EXPECT_MIXER if hooked else "",
        "iso_so_md5": EXPECT_ISOLATE if isolated else "",
        "iso_on": "0", "iso_state": "", "tmp_files": "", "log_mtime": "0",
    }
    return "\n".join(f"LX06KEY:{k}={v}" for k, v in vals.items()) + "\n"


class FakeDevice:
    def __init__(self, hooked=False, isolated=False, fw="1.94.13",
                 engine_pid=100, aivs_pid=200, unstable_after_on=False):
        self.hooked = hooked
        self.isolated = isolated
        self.fw = fw
        self.engine_pid = engine_pid
        self.aivs_pid = aivs_pid
        self.unstable_after_on = unstable_after_on
        self.hooked_seen = False
        self.post_on_probes = 0
        self.write_calls = []

    def runner(self, cmd, timeout, input_bytes=None):
        if "LX06KEY:fw=" in cmd and "echo" in cmd:  # PROBE_CMD
            pid = self.engine_pid
            if self.hooked_seen:
                self.post_on_probes += 1
            if self.unstable_after_on and self.hooked_seen and self.post_on_probes >= 2:
                pid += 999
            return (0, probe_lines(self.hooked, self.isolated, self.fw,
                                   pid, self.aivs_pid), "")
        if input_bytes is not None and "md5sum" in cmd:
            self.write_calls.append("upload")
            return (0, hashlib.md5(input_bytes).hexdigest() + "  /tmp/x.so\n", "")
        if "LX06KEY:bind_mounted=1" in cmd:
            self.write_calls.append("mount")
            return (0, "LX06KEY:bind_mounted=1\n", "")
        if 'if [ "hook" = "hook" ]' in cmd:
            self.write_calls.append("restart_hook")
            self.hooked = True
            self.isolated = True
            self.hooked_seen = True
            return (0, "LX06KEY:wait=hook pid=100 apid=200\n", "")
        if 'if [ "native" = "hook" ]' in cmd:
            self.write_calls.append("restart_native")
            self.hooked = False
            self.isolated = False
            return (0, "LX06KEY:wait=native pid=100 apid=200\n", "")
        if "umount" in cmd:
            self.write_calls.append("umount")
            return (0, "", "")
        if "rm -f" in cmd:
            self.write_calls.append("cleanup")
            return (0, "", "")
        return (0, "", "")


class HookManagerTest(unittest.TestCase):
    def manager(self, dev, **kw):
        opts = dict(key_path="/app/keys/lx06-ir/id_rsa", assets_dir=str(ASSETS),
                    bridge="127.0.0.1:9092", stability_s=0, runner=dev.runner)
        opts.update(kw)
        return Lx06HookManager(**opts)

    def test_auto_on_when_fingerprints_match(self):
        dev = FakeDevice()
        m = self.manager(dev, auto_on=True)
        out = m.ensure_ready()
        self.assertTrue(out["ok"])
        self.assertTrue(out["hooked"])
        self.assertTrue(out["isolated"])
        self.assertIn("upload", dev.write_calls)
        self.assertIn("mount", dev.write_calls)
        self.assertIn("restart_hook", dev.write_calls)

    def test_preflight_mismatch_refuses_without_writes(self):
        dev = FakeDevice(fw="1.99.9")
        m = self.manager(dev, auto_on=True)
        with self.assertRaises(HookManagerError) as ctx:
            m.ensure_ready()
        self.assertEqual(ctx.exception.error_code, "hook_preflight_failed")
        self.assertEqual(dev.write_calls, [])

    def test_auto_on_disabled_fails_closed(self):
        dev = FakeDevice()
        m = self.manager(dev, auto_on=False)
        with self.assertRaises(HookManagerError) as ctx:
            m.ensure_ready()
        self.assertEqual(ctx.exception.error_code, "hook_not_ready")
        self.assertEqual(dev.write_calls, [])

    def test_already_on_is_idempotent(self):
        dev = FakeDevice(hooked=True, isolated=True)
        m = self.manager(dev, auto_on=True)
        out = m.ensure_ready()
        self.assertTrue(out["ok"])
        self.assertEqual(dev.write_calls, [])

    def test_unstable_pid_rolls_back(self):
        dev = FakeDevice(unstable_after_on=True)
        m = self.manager(dev, auto_on=True, stability_s=0)
        with self.assertRaises(HookManagerError) as ctx:
            m.ensure_ready()
        self.assertEqual(ctx.exception.error_code, "hook_unstable")
        self.assertIn("restart_native", dev.write_calls)

    def test_release_auto_off(self):
        dev = FakeDevice(hooked=True, isolated=True)
        m = self.manager(dev, auto_off=True)
        out = m.release()
        self.assertTrue(out["ok"])
        self.assertIn("restart_native", dev.write_calls)

    def test_release_default_keeps_hooks(self):
        dev = FakeDevice(hooked=True, isolated=True)
        m = self.manager(dev, auto_off=False)
        self.assertIsNone(m.release())
        self.assertEqual(dev.write_calls, [])


if __name__ == "__main__":
    unittest.main()
