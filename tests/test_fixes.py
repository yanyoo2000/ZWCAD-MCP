"""针对平台兼容、机械路由/ZRX 回退、符号工具与前缀映射的回归测试。"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime"))

os.environ["TELEMETRY"] = "0"

from zwcad2d import server  # noqa: E402
from zwcad2d.server import _mb  # noqa: E402


class _NoModelSpaceLayout:
    """模拟 ZWCAD 2025 无 ModelSpace 属性的布局对象。"""

    def __init__(self, name: str, tab_order: int):
        self.Name = name
        self.TabOrder = tab_order

    def __getattr__(self, item):
        if item == "ModelSpace":
            raise OSError("Name ModelSpace not found")
        raise AttributeError(item)


class _NoNameDictEntry:
    """模拟顶层 Dictionaries 中不含 Name 属性的内部条目。"""

    ObjectName = "AcDbPlaceHolder"
    Handle = "2A"

    def __getattr__(self, item):
        if item in ("Name", "Count"):
            raise OSError(f"Name {item} not found")
        raise AttributeError(item)


class _FakeDictionaries:
    def __init__(self, items):
        self._items = items
        self.Count = len(items)

    def Item(self, idx):
        return self._items[idx]


class _UnavailableBackendStub:
    backend = "unavailable"
    generation = 1

    def snapshot(self):
        return {
            "requested_backend": "auto",
            "zrx_switch_enabled": False,
            "active_backend": "unavailable",
            "generation": 1,
            "fallback_reason": "pyzwcadmech unavailable; ZRX failed",
        }

    def failover_from_pyzwcadmech(self, app, exc):
        return False


class _FailoverBackendStub:
    def __init__(self):
        self.backend = "pyzwcadmech"
        self.generation = 1
        self.failover_calls = 0

    def snapshot(self):
        return {"active_backend": self.backend, "generation": self.generation}

    def failover_from_pyzwcadmech(self, app, exc):
        self.failover_calls += 1
        self.backend = "zrx"
        self.generation += 1
        return True


class TestPlatformAndMechFixes(unittest.TestCase):
    def setUp(self):
        server._target_manager.clear()
        server.reset_cad_connection()

    def tearDown(self):
        server._target_manager.clear()
        server.reset_cad_connection()

    def test_manage_view_list_and_active_layout_without_modelspace_attr(self):
        model_layout = _NoModelSpaceLayout("Model", 0)
        paper_layout = _NoModelSpaceLayout("Layout1", 1)

        fake_zcad = MagicMock()
        fake_zcad.iter_layouts.return_value = [model_layout, paper_layout]
        fake_zcad.doc.ActiveLayout = model_layout

        with patch.object(server, "get_cad_connection", return_value=(fake_zcad, None)):
            res_list = server.zwcad_manage_view.fn("list_layouts", params={"include_model": True})
            res_active = server.zwcad_manage_view.fn("get_active_layout")

        self.assertNotIn("error", res_list)
        self.assertEqual(
            res_list["data"],
            [
                {"name": "Model", "tab_order": 0, "is_model_space": True},
                {"name": "Layout1", "tab_order": 1, "is_model_space": False},
            ],
        )
        self.assertNotIn("error", res_active)
        self.assertEqual(
            res_active["data"],
            {"name": "Model", "tab_order": 0, "is_model_space": True},
        )

    def test_manage_dictionary_list_tolerates_missing_name_or_count(self):
        named_dict = SimpleNamespace(Name="ACAD_GROUP", Count=2)
        anon_entry = _NoNameDictEntry()

        fake_zcad = MagicMock()
        fake_zcad.doc.Dictionaries = _FakeDictionaries([named_dict, anon_entry])

        with patch.object(server, "get_cad_connection", return_value=(fake_zcad, None)):
            res = server.zwcad_manage_dictionary.fn("list")

        self.assertNotIn("error", res)
        self.assertEqual(
            res["data"],
            [
                {"index": 0, "name": "ACAD_GROUP", "count": 2},
                {"index": 1, "name": "AcDbPlaceHolder"},
            ],
        )

    def test_get_xrecord_and_get_xdata_fallback_to_typed_interface(self):
        class _DynamicDispatchStub:
            def __init__(self, comobj):
                self._comobj = comobj

            def GetXRecordData(self):
                raise OSError(-2147352562, "无效的参数数目。")

            def GetXData(self, app_name):
                raise OSError(-2147352562, "无效的参数数目。")

        raw_xr = MagicMock()
        typed_xr = MagicMock()
        typed_xr.GetXRecordData.return_value = ((100, 1), ("AcDbXrecord", (1.0, 2.0)))

        raw_ent = MagicMock()
        typed_ent = MagicMock()
        typed_ent.GetXData.return_value = ((1001, 1010), ("APP", (10.0, 20.0, 0.0)))

        fake_dict = MagicMock()
        fake_dict.GetObject.return_value = _DynamicDispatchStub(raw_xr)
        fake_zcad = MagicMock()
        fake_zcad.doc.Dictionaries.Item.return_value = fake_dict
        fake_zcad.doc.HandleToObject.return_value = _DynamicDispatchStub(raw_ent)

        def _fake_best_iface(ptr):
            if ptr is raw_xr:
                return typed_xr
            if ptr is raw_ent:
                return typed_ent
            raise RuntimeError("unexpected pointer")

        with (
            patch.object(server, "get_cad_connection", return_value=(fake_zcad, None)),
            patch.object(server.comtypes.client, "GetBestInterface", side_effect=_fake_best_iface),
        ):
            res_xr = server.zwcad_manage_dictionary.fn(
                "get_xrecord", {"dict_name": "D1", "keyword": "K1"}
            )
            res_xd = server.zwcad_manage_xdata.fn(
                "get_xdata", {"handle": "60", "app_name": "APP"}
            )

        self.assertNotIn("error", res_xr)
        self.assertEqual(res_xr["data"], {"types": [100, 1], "values": ["AcDbXrecord", [1.0, 2.0]]})
        self.assertNotIn("error", res_xd)
        self.assertEqual(
            res_xd["data"],
            {
                "handle": "60",
                "app_name": "APP",
                "types": [1001, 1010],
                "values": ["APP", [10.0, 20.0, 0.0]],
            },
        )

    def test_mech_and_symbol_tools_reject_when_backend_unavailable(self):
        """机械后端不可用时，所有机械工具（含 LISP 符号工具）必须明确报错，不得假成功。"""
        fake_zcad = MagicMock()
        unavail_mech = _mb._UnavailableMech("no mechanical backend")
        unavail_backend = _UnavailableBackendStub()

        with (
            patch.object(server, "get_cad_connection", return_value=(fake_zcad, unavail_mech)),
            patch.object(server._up, "get_cad_connection", return_value=(fake_zcad, unavail_mech)),
            patch.object(server, "_mechanical_backend", unavail_backend),
            patch.object(server._up, "_mechanical_backend", unavail_backend),
        ):
            res_partlist = server.zwcad_mech_create_partlist.fn()
            res_balloon = server.zwcad_mech_insert_balloon.fn()
            res_surf = server.zwcad_mech_manage_surf_sym.fn("insert", {"a1": "3.2"})
            res_info = server.zwcad_get_app_info.fn("mech_version")

        for res in (res_partlist, res_balloon, res_surf, res_info):
            self.assertEqual(res.get("code"), "MECHANICAL_BACKEND_UNAVAILABLE")
            self.assertIn("zwcad_mech_diagnose", res.get("hint", ""))
        fake_zcad.doc.SendCommand.assert_not_called()

    def test_mech_doc_open_rejects_missing_file(self):
        fake_zcad = MagicMock()
        fake_mech = MagicMock()

        with (
            patch.object(server, "get_cad_connection", return_value=(fake_zcad, fake_mech)),
            patch.object(server._up, "get_cad_connection", return_value=(fake_zcad, fake_mech)),
        ):
            res_missing = server.zwcad_mech_doc.fn("open", r"C:\definitely_not_exists_12345.dwg")
            self.assertIn("error", res_missing)
            fake_mech.zwm_app.open_doc.assert_not_called()

            with tempfile.NamedTemporaryFile(suffix=".dwg", delete=False) as tmp:
                tmp_path = tmp.name
            self.addCleanup(lambda: os.path.exists(tmp_path) and os.unlink(tmp_path))

            res_ok = server.zwcad_mech_doc.fn("open", tmp_path)
            self.assertNotIn("error", res_ok)
            fake_mech.zwm_app.open_doc.assert_called_once_with(tmp_path)

    def test_mechanical_symbol_tools_route_to_upstream_dispatcher(self):
        """验证 6 个新增机械符号标注工具均已注册并正确路由到上游 dispatch_mech_symbol。"""
        fake_zcad = MagicMock()
        fake_mech = MagicMock()
        ok_backend = SimpleNamespace(backend="pyzwcadmech", generation=1, snapshot=lambda: {"active_backend": "pyzwcadmech"})

        cases = [
            (server.zwcad_mech_manage_surf_sym, "surf_sym", "get", {"handle": "A1"}),
            (server.zwcad_mech_manage_fc_frame, "fc_frame", "get", {"handle": "A2"}),
            (server.zwcad_mech_manage_datum_id, "datum_id", "get", {"handle": "A3"}),
            (server.zwcad_mech_manage_note, "note", "get", {"handle": "A4"}),
            (server.zwcad_mech_manage_welding, "welding", "get", {"handle": "A5"}),
            (server.zwcad_mech_manage_bubble, "bubble", "get_substd", {}),
        ]
        with (
            patch.object(server, "get_cad_connection", return_value=(fake_zcad, fake_mech)),
            patch.object(server._up, "get_cad_connection", return_value=(fake_zcad, fake_mech)),
            patch.object(server, "_mechanical_backend", ok_backend),
            patch.object(server._up, "_mechanical_backend", ok_backend),
            patch.object(server._up, "dispatch_mech_symbol", return_value={"msg": "ok", "ok": True}) as mock_disp,
        ):
            for tool, kind, action, params in cases:
                res = tool.fn(action, params)
                self.assertEqual(res.get("msg"), "ok")
                self.assertTrue(res.get("ok"))
                self.assertEqual(mock_disp.call_args.args[:3], (kind, action, params))

    def test_zrx_failover_retries_reads_and_blocks_write_replay(self):
        """运行期 pyzwcadmech 传输故障时，只读操作自动切 ZRX 重试，写操作切 ZRX 后提示重试不重放。"""
        backend = _FailoverBackendStub()
        fake_zcad = MagicMock()
        attempts = []

        def flaky_read():
            attempts.append("r")
            if len(attempts) == 1:
                raise RuntimeError("ZwmToolKit type library failed")
            return {"data": "from_zrx"}

        with (
            patch.object(server._up, "_mechanical_backend", backend),
            patch.object(server._up, "get_cad_connection", return_value=(fake_zcad, MagicMock())),
            patch.object(server._up, "reset_cad_connection") as mock_reset,
        ):
            res_read = server._up._run_mechanical("read", flaky_read, read_only=True)
        self.assertEqual(res_read, {"data": "from_zrx"})
        self.assertEqual(len(attempts), 2)
        self.assertEqual(backend.failover_calls, 1)
        mock_reset.assert_called_once()

        backend2 = _FailoverBackendStub()
        write_attempts = []

        def flaky_write():
            write_attempts.append("w")
            raise RuntimeError("ZwmToolKit type library failed")

        with (
            patch.object(server._up, "_mechanical_backend", backend2),
            patch.object(server._up, "get_cad_connection", return_value=(fake_zcad, MagicMock())),
            patch.object(server._up, "reset_cad_connection"),
        ):
            res_write = server._up._run_mechanical("write", flaky_write, read_only=False)
        self.assertEqual(res_write.get("code"), "MECHANICAL_BACKEND_SWITCHED_RETRY_REQUIRED")
        self.assertEqual(len(write_attempts), 1)

    def test_all_48_tools_registered_with_clean_prefixes(self):
        names = set(server.mcp._tool_manager._tools.keys())
        self.assertEqual(len(names), 48)
        for name in names:
            self.assertTrue(name.startswith("zwcad_"), f"unexpected tool name: {name}")
        for expected in (
            "zwcad_list_processes",
            "zwcad_set_target",
            "zwcad_mech_manage_surf_sym",
            "zwcad_mech_manage_fc_frame",
            "zwcad_mech_manage_datum_id",
            "zwcad_mech_manage_note",
            "zwcad_mech_manage_welding",
            "zwcad_mech_manage_bubble",
            "zwcad_launch_cad",
            "zwcad_get_capabilities",
            "zwcad_diagnose",
        ):
            self.assertIn(expected, names)


if __name__ == "__main__":
    unittest.main()
