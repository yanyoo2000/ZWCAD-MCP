"""连接管理、多实例目标锁定与诊断探测回归测试（纯 mock，不依赖运行中的 CAD）。"""

from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime"))

# 避免导入 server 时向默认测试路径或公网初始化统计后台
os.environ["TELEMETRY"] = "0"

from zwcad2d import server  # noqa: E402


class _FakeBackend:
    def __init__(self, backend: str = "uninitialized"):
        self.backend = backend
        self.generation = 1
        self.preflight_calls = []
        self.create_calls = []

    def preflight(self, app=None):
        self.preflight_calls.append(app)
        self.backend = "pyzwcadmech"
        self.generation += 1
        return self.snapshot()

    def create_connection(self, cad_app):
        self.create_calls.append(cad_app)
        return MagicMock(name="mech_conn")

    def snapshot(self):
        return {
            "requested_backend": "auto",
            "zrx_switch_enabled": False,
            "active_backend": self.backend,
            "generation": self.generation,
            "zrx_path": "zrx/ZWMechMCP.zrx",
            "fallback_reason": None,
            "startup_probe": {},
            "zrx_error": None,
            "bridge_info": None,
        }

    def _resolve_zrx_path(self):
        return Path(__file__)


class TestCadConnection(unittest.TestCase):
    def setUp(self):
        server._target_manager.clear()
        server.reset_cad_connection()

    def tearDown(self):
        server._target_manager.clear()
        server.reset_cad_connection()

    def test_platform_connection_does_not_trigger_mechanical_preflight(self):
        """普通平台调用不触发机械后端预检，避免非机械版 ZWCAD 卡顿或误加载 ZRX。"""
        fake_zcad = MagicMock()
        fake_zcad.model.Count = 0
        fake_backend = _FakeBackend("uninitialized")

        with (
            patch.object(server, "ZwCAD", return_value=fake_zcad) as mock_zwcad,
            patch.object(server, "_mechanical_backend", fake_backend),
        ):
            zcad_conn, mech_conn = server.get_cad_connection(require_mechanical=False)

        self.assertIs(zcad_conn, fake_zcad)
        self.assertIsNone(mech_conn)
        mock_zwcad.assert_called_once_with(create_if_not_exists=False)
        self.assertEqual(fake_backend.preflight_calls, [])
        self.assertEqual(fake_backend.create_calls, [])

    def test_require_mechanical_does_not_launch_when_no_cad(self):
        """无活动 CAD 且 create_if_not_exists=False 时，禁止触发机械预检或偷偷拉起进程。"""
        fake_zcad = MagicMock()
        type(fake_zcad).app = property(lambda self: (_ for _ in ()).throw(OSError("MK_E_UNAVAILABLE")))
        fake_backend = _FakeBackend("uninitialized")

        with (
            patch.object(server, "ZwCAD", return_value=fake_zcad),
            patch.object(server, "_mechanical_backend", fake_backend),
        ):
            with self.assertRaises(OSError):
                server.get_cad_connection(require_mechanical=True, create_if_not_exists=False)

        self.assertEqual(fake_backend.preflight_calls, [])
        self.assertEqual(fake_backend.create_calls, [])

    def test_require_mechanical_passes_active_cad_app(self):
        """存在活动 CAD 时，应先将 zcad_conn.app 传给预检与机械后端连接创建。"""
        fake_app = object()
        fake_zcad = MagicMock()
        fake_zcad.app = fake_app
        fake_backend = _FakeBackend("uninitialized")

        with (
            patch.object(server, "ZwCAD", return_value=fake_zcad),
            patch.object(server, "_mechanical_backend", fake_backend),
        ):
            zcad_conn, mech_conn = server.get_cad_connection(require_mechanical=True)

        self.assertIs(zcad_conn, fake_zcad)
        self.assertIsNotNone(mech_conn)
        self.assertEqual(fake_backend.preflight_calls, [fake_app])
        self.assertEqual(fake_backend.create_calls, [fake_app])

    def test_pinned_target_routes_cad_and_mechanical_to_selected_app(self):
        """通过 zwcad_set_target 锁定实例后，平台与机械连接均绑定到该目标实例。"""
        pinned_app = MagicMock(name="pinned_app")
        pinned_app.Caption = "ZWCAD 2026 - Drawing2.dwg"
        target = {
            "pid": 2026,
            "creation_time": "133456789012345678",
            "executable_path": r"C:\Apps\ZWCAD.exe",
        }
        fake_backend = _FakeBackend("pyzwcadmech")

        class _StubZwCAD:
            def __init__(self, create_if_not_exists=False, visible=True):
                self.create_if_not_exists = create_if_not_exists
                self.model = MagicMock(Count=1)

        with (
            patch.object(server._target_manager, "set_target", return_value=pinned_app) as mock_set,
            patch.object(server._target_manager, "_mode", "pinned", create=True),
        ):
            res = server.zwcad_set_target.fn(**target)
        self.assertNotIn("error", res)
        mock_set.assert_called_once_with(target, source="session", resolve_now=True)

        with (
            patch.object(server, "ZwCAD", _StubZwCAD),
            patch.object(server, "_mechanical_backend", fake_backend),
            patch.object(server._target_manager, "get", return_value=pinned_app),
        ):
            server._target_manager._target = target
            zcad_conn, _ = server.get_cad_connection(require_mechanical=True)
            self.assertIs(zcad_conn.app, pinned_app)
            self.assertFalse(zcad_conn.create_if_not_exists)
            self.assertEqual(fake_backend.create_calls, [pinned_app])

    def test_capabilities_reports_unavailable_when_app_fails(self):
        """zcad_conn.app 不可用时，platform.available 必须为 False 而非误报 True。"""
        fake_zcad = MagicMock()
        type(fake_zcad).app = property(lambda self: (_ for _ in ()).throw(OSError("no active cad")))

        with patch.object(server, "get_cad_connection", return_value=(fake_zcad, None)):
            caps = server._collect_zwcad_2d_capabilities(probe_cad=True)

        self.assertFalse(caps["platform"]["available"])
        self.assertIn("no active cad", caps["platform"]["error"])
        self.assertEqual(caps["tool_catalog"]["platform_core"], 29)
        self.assertEqual(caps["tool_catalog"]["mechanical_extension"], 17)
        self.assertEqual(caps["tool_catalog"]["zwcad_2d_diagnostics"], 2)

    def test_distinguishes_not_installed_vs_not_running_in_errors_and_launch(self):
        """未安装 ZWCAD 时毫秒级返回 CAD_NOT_INSTALLED，不误报启动超时；已安装未启动返回 CAD_NOT_RUNNING。"""
        not_installed = {
            "supported": True,
            "com_registered": False,
            "curver": None,
            "com_server_path": None,
            "com_server_exists": False,
            "install_dirs": [],
            "installed": False,
            "com_ready": False,
        }
        installed_ready = {
            "supported": True,
            "com_registered": True,
            "curver": "ZWCAD.Application.2026",
            "com_server_path": r"C:\Program Files\ZWSOFT\ZWCAD 2026\ZWCAD.exe",
            "com_server_exists": True,
            "install_dirs": [r"C:\Program Files\ZWSOFT\ZWCAD 2026"],
            "installed": True,
            "com_ready": True,
        }

        with (
            patch.object(server, "_probe_zwcad_installation", return_value=not_installed),
            patch.object(server, "get_cad_connection") as mock_conn,
        ):
            launch_res = server.zwcad_launch_cad.fn(create_new_drawing=True, wait_timeout=30.0)
            err_res = server._up._err("获取应用信息(cad)", OSError(-2147221005, "无效的类字符串"))

        mock_conn.assert_not_called()
        self.assertEqual(launch_res.get("code"), "CAD_NOT_INSTALLED")
        self.assertTrue(launch_res.get("hard_blocker"))
        self.assertFalse(launch_res.get("retryable"))
        self.assertEqual(err_res.get("code"), "CAD_NOT_INSTALLED")
        self.assertTrue(err_res.get("hard_blocker"))

        with patch.object(server, "_probe_zwcad_installation", return_value=installed_ready):
            not_run_res = server._up._err("批量绘图", OSError(-2147221021, "操作无法使用"))
        self.assertEqual(not_run_res.get("code"), "CAD_NOT_RUNNING")
        self.assertFalse(not_run_res.get("hard_blocker"))
        self.assertTrue(not_run_res.get("retryable"))
        self.assertIn("zwcad_launch_cad", not_run_res.get("hint", ""))

    def test_diagnose_and_list_processes_report_install_status(self):
        """未安装场景下 diagnose 与 list_processes 均明确给出硬阻断结论而非错误建议。"""
        not_installed = {
            "supported": True,
            "com_registered": False,
            "curver": None,
            "com_server_path": None,
            "com_server_exists": False,
            "install_dirs": [],
            "installed": False,
            "com_ready": False,
        }
        with (
            patch.object(server, "_probe_zwcad_installation", return_value=not_installed),
            patch.object(
                server,
                "get_cad_connection",
                side_effect=OSError(-2147221005, "无效的类字符串"),
            ),
            patch.object(server._up.pb, "running_applications", return_value=[]),
        ):
            diag = server.zwcad_diagnose.fn(probe_cad=True)
            procs = server.zwcad_list_processes.fn()

        self.assertTrue(diag["hard_blocker"])
        self.assertEqual(diag["blocker_code"], "CAD_NOT_INSTALLED")
        self.assertEqual(diag["platform"]["status"], "not_installed")
        self.assertIn("未安装", diag["summary"])
        self.assertTrue(any("勿重试" in r or "下载安装" in r for r in diag["recommendations"]))
        self.assertFalse(any("启动一个 ZWCAD 系列产品" in r for r in diag["recommendations"]))

        self.assertEqual(procs["processes"], [])
        self.assertTrue(procs["hard_blocker"])
        self.assertEqual(procs["code"], "CAD_NOT_INSTALLED")
        self.assertIn("未安装", procs["msg"])

    def test_mcp_server_declares_instructions_and_tool_prereqs(self):
        self.assertTrue(server.mcp.instructions)
        self.assertIn("Windows", server.mcp.instructions)
        self.assertIn("zwcad_diagnose", server.mcp.instructions)
        draw_desc = server.mcp._tool_manager._tools["zwcad_draw_batch"].description
        self.assertIn("运行前提", draw_desc)
        diag_desc = server.mcp._tool_manager._tools["zwcad_diagnose"].description
        self.assertIn("ZWCAD", diag_desc)
        self.assertIn("无需提前启动", diag_desc)

    def test_non_windows_stub_registration_and_capabilities(self):
        """非 Windows 环境下无需 COM 依赖也可注册全量 45+3=48 个工具并返回清晰阻断。"""
        from fastmcp import FastMCP

        stub_mcp = FastMCP(name="non-win-test")
        with (
            patch.object(server, "_up", None),
            patch.object(server, "_mechanical_backend", None),
            patch.object(server, "_target_manager", None),
            patch.object(server.sys, "platform", "darwin"),
        ):
            p_cnt, m_cnt = server._register_upstream_tools(target_mcp=stub_mcp, update_globals=False)
            caps = server._collect_zwcad_2d_capabilities(probe_cad=True)
            tool_obj = stub_mcp._tool_manager._tools["zwcad_draw_batch"]
            res = tool_obj.fn(entities=[])

        self.assertEqual(p_cnt + m_cnt, 45)
        self.assertEqual(caps["blocker_code"], "PLATFORM_UNSUPPORTED")
        self.assertTrue(caps["hard_blocker"])
        self.assertEqual(res["code"], "PLATFORM_UNSUPPORTED")
        self.assertIn("Windows", res["error"])


if __name__ == "__main__":
    unittest.main()
