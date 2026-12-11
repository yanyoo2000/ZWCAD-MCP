"""
ZWCAD-2D MCP Server（上层薄封装入口）

核心 CAD 与中望机械能力原样镜像在 ``runtime/zwcad2d/upstream/``
（同步自 john0909/ZWCAD-Mechanical-MCP，原则上不手改上游源码）。
本模块只负责：
1. 创建带真实版本号与遥测中间件的 FastMCP 实例；
2. 统一连接管理：整合上游多实例目标锁定与 ZRX 回退，同时保持按需加载机械后端、
   不在无活动 CAD 时越权拉起进程；
3. 按前缀映射表将上游工具注册为 ``zwcad_*`` / ``zwcad_mech_*``，并集中承载少量
   向后兼容修复与平台增强工具（``zwcad_launch_cad``、``zwcad_get_capabilities``、
   ``zwcad_diagnose``）。
"""

from __future__ import annotations

import functools
import importlib.util
import inspect
import json
import logging
import os
import re
import sys
import threading
import time
from pathlib import Path

from fastmcp import FastMCP
from fastmcp.tools.tool import FunctionTool

if sys.platform == "win32":
    import pythoncom
    from pyzwcad import ZwCAD
else:
    pythoncom = None  # type: ignore[assignment]
    ZwCAD = None  # type: ignore[assignment]

logging.basicConfig(
    stream=sys.stderr,
    level=logging.INFO,
    format='[%(asctime)s] %(levelname)s: %(message)s',
)
logger = logging.getLogger(__name__)

if pythoncom is not None:
    try:
        pythoncom.CoInitializeEx(pythoncom.COINIT_APARTMENTTHREADED)
    except Exception:
        pass

# 先让普通 ZWCAD COM 包装仅在内存中生成，避免某些中文版类型库触发
# comtypes 的 mbcs 磁盘缓存解码错误。
comtypes = None  # type: ignore[assignment]
if sys.platform == "win32":
    try:
        import comtypes.client

        comtypes.client.gen_dir = None
    except Exception:
        comtypes = None  # type: ignore[assignment]

# 将 upstream/ 加入 sys.path，保持上游模块内裸 import 与子进程探测零修改可用
_UPSTREAM_DIR = str(Path(__file__).resolve().parent / "upstream")
if _UPSTREAM_DIR not in sys.path:
    sys.path.insert(0, _UPSTREAM_DIR)

from . import __version__  # noqa: E402

if sys.platform == "win32":
    import mechanical_backend as _mb  # noqa: E402
    import process_binding as _pb  # noqa: E402
    from .upstream import server as _up  # noqa: E402
else:
    _mb = None  # type: ignore[assignment]
    _pb = None  # type: ignore[assignment]
    _up = None  # type: ignore[assignment]


# 渠道标识，用于统计区分用户从哪条路装到的。
# bridge.js 启动时会设置 ZWCAD_MCP_CHANNEL；直连（uvx / pip）时按环境推断。
def _detect_channel() -> str:
    explicit = os.environ.get("ZWCAD_MCP_CHANNEL")
    if explicit:
        return explicit
    if (
        os.environ.get("ZAP_PYTHON_PROFILE")
        or os.environ.get("ZAP_PYTHON_RESOURCES")
        or (sys.argv and os.path.basename(sys.argv[0]).lower() == "run-zwcad-mcp.py")
    ):
        return "zap"
    from .telemetry.config import is_offline_bundle

    if is_offline_bundle():
        return "offline"
    return "pypi"


_TELEMETRY_CHANNEL = _detect_channel()

_SERVER_INSTRUCTIONS = (
    "本 MCP 服务仅支持在 Windows 上运行，核心绘图、查询与标注工具均依赖本机已安装并启动 Windows 版中望 CAD（ZWCAD）。\n"
    "开始操作前建议先用 zwcad_diagnose、zwcad_get_capabilities 或 zwcad_list_processes 核查环境与实例状态（首次安装 Python 运行时可先调用 zwcad_wait_ready）：\n"
    "- 若返回 code=CAD_NOT_INSTALLED / CAD_COM_NOT_REGISTERED（hard_blocker=true），属于硬阻断，请立即停止调用操作型工具并告知用户先安装中望 CAD。\n"
    "- 若返回 code=CAD_NOT_RUNNING（本机已安装但未启动），可先调用 zwcad_launch_cad 拉起 ZWCAD 并新建/打开图纸。"
)

# 把版本号与全局运行说明传给 FastMCP，让客户端 initialize 响应反映真实版本与前置依赖。
mcp = FastMCP(
    name="ZWCAD-2D MCP Server",
    version=__version__,
    instructions=_SERVER_INSTRUCTIONS,
)

# 使用统计中间件挂在我们的 mcp 上，统一采集带 zwcad_* 前缀的公开工具名。
from . import telemetry  # noqa: E402

try:
    telemetry.install(mcp, version=__version__, channel=_TELEMETRY_CHANNEL)
except Exception as exc:  # noqa: BLE001
    print(f"[zwcad-mcp] 使用统计初始化失败，已跳过：{exc}", file=sys.stderr)


# ============================================================
# 统一连接管理（多实例绑定 + 按需机械后端 + 不越权拉起 CAD）
# ============================================================

_call_ctx = threading.local()
_mechanical_backend = _up._mechanical_backend if _up is not None else None
_target_manager = _up._target_manager if _up is not None else None


def _make_cad_connection(create_if_not_exists: bool = False):
    """构建平台 CAD 连接；pinned 模式下严格复核目标实例，默认不越权拉起新进程。"""
    if _target_manager.mode != "pinned":
        if not _up._legacy_bind_warned:
            _up._legacy_bind_warned = True
            logger.warning(
                "未锁定 ZWCAD 目标实例，使用默认 ROT 行为；"
                "可用 zwcad_list_processes + zwcad_set_target 或 ZWMECH_TARGET 锁定实例"
            )
        return ZwCAD(create_if_not_exists=create_if_not_exists)

    class _PinnedZwCAD(ZwCAD):
        app = property(lambda self: _target_manager.get())
        Application = app

    return _PinnedZwCAD(create_if_not_exists=False)


def _create_mechanical_for_app(cad_app):
    """在已确认活动 CAD 存在的前提下，按需执行机械后端预检并建立连接。"""
    if _mechanical_backend.backend == "uninitialized":
        _mechanical_backend.preflight(app=cad_app)
    try:
        return _mechanical_backend.create_connection(cad_app)
    except _mb.MechanicalBackendError as exc:
        logger.warning("机械后端连接创建失败: %s", exc)
        _mechanical_backend.preflight(app=cad_app)
        return _mechanical_backend.create_connection(cad_app)


def get_cad_connection(
    require_mechanical: bool | None = None,
    create_if_not_exists: bool = False,
):
    """获取当前线程的 ZWCAD 平台连接与按需机械连接。

    require_mechanical:
        None 时跟随当前工具调用上下文（机械工具为 True，平台工具为 False）；
        普通平台工具不触发机械探针，避免在非机械版 ZWCAD 上空等或误加载 ZRX。
    create_if_not_exists:
        默认 False，仅 zwcad_launch_cad 与 zwcad_manage_document(open) 显式传 True。
    """
    need_mech = (
        bool(getattr(_call_ctx, "require_mechanical", False))
        if require_mechanical is None
        else require_mechanical
    )
    mech_gen = _mechanical_backend.generation
    bind_gen = _target_manager.generation
    cached = getattr(_up._thread_state, "cad_conn", None)
    if cached is not None and cached[0] == mech_gen and cached[1] == bind_gen:
        try:
            _ = cached[2].model.Count
            zcad_conn, mech_conn = cached[2], cached[3]
            if need_mech and mech_conn is None:
                cad_app = _target_manager.get() if _target_manager.mode == "pinned" else zcad_conn.app
                mech_conn = _create_mechanical_for_app(cad_app)
                _up._thread_state.cad_conn = (
                    _mechanical_backend.generation,
                    _target_manager.generation,
                    zcad_conn,
                    mech_conn,
                )
            return zcad_conn, mech_conn
        except Exception:
            _up._thread_state.cad_conn = None

    try:
        pythoncom.CoInitializeEx(pythoncom.COINIT_APARTMENTTHREADED)
    except Exception:
        pass

    pinned_app = _target_manager.get() if _target_manager.mode == "pinned" else None
    zcad_conn = _make_cad_connection(create_if_not_exists=create_if_not_exists)
    mech_conn = None
    if need_mech:
        # 必须先拿到真实活动 CAD 对象，防止在无 CAD 运行时越权拉起进程。
        cad_app = pinned_app if pinned_app is not None else zcad_conn.app
        mech_conn = _create_mechanical_for_app(cad_app)

    _up._thread_state.cad_conn = (
        _mechanical_backend.generation,
        _target_manager.generation,
        zcad_conn,
        mech_conn,
    )
    return zcad_conn, mech_conn


def reset_cad_connection():
    """清除当前线程连接缓存与样式路径缓存。"""
    _up._thread_state.cad_conn = None
    _up._styles_base_path_cache = None


_ORIG_UP_ERR = _up._err if _up is not None else None


def _probe_zwcad_installation() -> dict:
    """轻量探测本机 Windows 下 ZWCAD 安装与 COM 注册状态（只读注册表与常见目录，耗时数毫秒）。"""
    if sys.platform != "win32":
        return {
            "supported": False,
            "com_registered": False,
            "curver": None,
            "com_server_path": None,
            "com_server_exists": False,
            "install_dirs": [],
            "installed": False,
            "com_ready": False,
        }

    try:
        import winreg
    except ImportError:
        winreg = None

    def _read_reg_default(hive, subkey: str) -> str | None:
        if winreg is None:
            return None
        try:
            with winreg.OpenKey(hive, subkey) as key:
                val, _ = winreg.QueryValueEx(key, "")
                return str(val).strip() if val is not None else None
        except OSError:
            return None

    clsid = _read_reg_default(winreg.HKEY_CLASSES_ROOT, r"ZWCAD.Application\CLSID") if winreg else None
    curver = _read_reg_default(winreg.HKEY_CLASSES_ROOT, r"ZWCAD.Application\CurVer") if winreg else None
    if not clsid and curver:
        clsid = _read_reg_default(winreg.HKEY_CLASSES_ROOT, rf"{curver}\CLSID")

    com_server_path = None
    com_server_exists = False
    if clsid and winreg:
        raw_cmd = _read_reg_default(winreg.HKEY_CLASSES_ROOT, rf"CLSID\{clsid}\LocalServer32")
        if raw_cmd:
            cleaned = raw_cmd.strip()
            if cleaned.startswith('"') and '"' in cleaned[1:]:
                exe_path = cleaned[1:cleaned.index('"', 1)]
            else:
                exe_path = re.split(r"\s+/", cleaned, maxsplit=1)[0].strip()
            com_server_path = exe_path or None
            if com_server_path:
                com_server_exists = os.path.isfile(com_server_path)

    install_dirs: list[str] = []
    seen_dirs: set[str] = set()

    def _add_dir(path_str: str | None) -> None:
        if not path_str:
            return
        norm = os.path.normcase(os.path.normpath(path_str))
        if norm not in seen_dirs and os.path.isdir(path_str):
            seen_dirs.add(norm)
            install_dirs.append(path_str)

    if winreg is not None:
        for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
            for base in (r"SOFTWARE\ZWSOFT", r"SOFTWARE\WOW6432Node\ZWSOFT"):
                for prod in ("ZWCAD", "ZWCADM"):
                    sub = rf"{base}\{prod}"
                    try:
                        with winreg.OpenKey(hive, sub) as key:
                            idx = 0
                            while idx < 32:
                                try:
                                    ver_name = winreg.EnumKey(key, idx)
                                    idx += 1
                                except OSError:
                                    break
                                if ver_name.upper() == "ZRX":
                                    continue
                                try:
                                    with winreg.OpenKey(key, ver_name) as vk:
                                        for val_name in ("Location", "InstallPath", "Path", "CurDir"):
                                            try:
                                                v, _ = winreg.QueryValueEx(vk, val_name)
                                                if isinstance(v, str) and v.strip():
                                                    _add_dir(v.strip())
                                            except OSError:
                                                pass
                                except OSError:
                                    pass
                    except OSError:
                        pass

    for env_key in ("ProgramFiles", "ProgramFiles(x86)"):
        root = os.environ.get(env_key)
        if not root:
            continue
        zw_root = os.path.join(root, "ZWSOFT")
        if not os.path.isdir(zw_root):
            continue
        try:
            for entry in os.listdir(zw_root):
                if "zwcad" not in entry.lower():
                    continue
                cand = os.path.join(zw_root, entry)
                if os.path.isfile(os.path.join(cand, "ZWCAD.exe")) or os.path.isfile(
                    os.path.join(cand, "ZWCADM.exe")
                ):
                    _add_dir(cand)
        except OSError:
            pass

    if com_server_exists and com_server_path:
        _add_dir(os.path.dirname(com_server_path))

    com_registered = bool(clsid)
    installed = com_registered or len(install_dirs) > 0
    com_ready = com_registered and (com_server_path is None or com_server_exists)
    return {
        "supported": True,
        "com_registered": com_registered,
        "curver": curver,
        "com_server_path": com_server_path,
        "com_server_exists": com_server_exists,
        "install_dirs": install_dirs,
        "installed": installed,
        "com_ready": com_ready,
    }


def _classify_cad_error(e: Exception) -> tuple[str | None, dict | None]:
    """判定异常是否属于 ZWCAD 未安装 / COM 未注册 / 未启动。"""
    err_str = str(e)
    low = err_str.lower()

    is_class_unregistered = (
        "-2147221005" in err_str
        or "-2147221164" in err_str
        or "无效的类字符串" in err_str
        or "invalid class string" in low
        or "没有注册类" in err_str
        or "class not registered" in low
    )
    is_not_running = (
        "-2147221021" in err_str
        or "操作无法使用" in err_str
        or "operation unavailable" in low
        or "mk_e_unavailable" in low
        or "no active" in low
        or "zwcad is not running" in low
        or "未运行" in err_str
        or "启动超时" in err_str
        or "targeterror" in low
    )

    if not (is_class_unregistered or is_not_running):
        return None, None

    install_info = _probe_zwcad_installation()
    if not install_info.get("supported", True):
        return "PLATFORM_UNSUPPORTED", install_info
    if is_class_unregistered or not install_info.get("com_registered"):
        if install_info.get("install_dirs"):
            return "CAD_COM_NOT_REGISTERED", install_info
        return "CAD_NOT_INSTALLED", install_info
    if not install_info.get("com_ready"):
        return "CAD_COM_NOT_REGISTERED", install_info
    if is_not_running:
        return "CAD_NOT_RUNNING", install_info
    return None, install_info


def _build_cad_blocker_error(action: str, err_str: str, cad_code: str, install_info: dict) -> dict:
    """构建带清晰阻断语义与可落地建议的结构化错误。"""
    if cad_code == "PLATFORM_UNSUPPORTED":
        return {
            "error": f"{action}失败：当前系统不支持（仅支持 Windows 电脑上的中望 CAD）",
            "code": "PLATFORM_UNSUPPORTED",
            "hard_blocker": True,
            "retryable": False,
            "hint": "本产品仅支持 Windows 电脑（需搭配 Windows 版 ZWCAD），请勿重试并直接告知用户。",
        }
    if cad_code == "CAD_NOT_INSTALLED":
        return {
            "error": (
                f"{action}失败：硬阻断 — 本机未安装 Windows 版中望 CAD（ZWCAD），"
                f"ZWCAD.Application COM 组件未注册（{err_str}）"
            ),
            "code": "CAD_NOT_INSTALLED",
            "hard_blocker": True,
            "retryable": False,
            "hint": (
                "硬阻断：本机未安装中望 CAD（ZWCAD）。请勿继续重试任何绘图、查询或 zwcad_launch_cad 工具，"
                "也无需绕行排查注册表，直接告知用户先下载安装 Windows 版中望 CAD：https://www.zwsoft.cn/product/zwcad"
            ),
            "installation": install_info,
        }
    if cad_code == "CAD_COM_NOT_REGISTERED":
        return {
            "error": (
                f"{action}失败：硬阻断 — 检测到本机 ZWCAD 安装目录，"
                f"但 ZWCAD.Application COM 组件未正确注册或可执行文件缺失（{err_str}）"
            ),
            "code": "CAD_COM_NOT_REGISTERED",
            "hard_blocker": True,
            "retryable": False,
            "hint": (
                "硬阻断：ZWCAD COM 组件未注册，无法自动拉起。"
                "请停止重试并告知用户：以管理员身份启动一次中望 CAD 或执行修复安装后再重连。"
            ),
            "installation": install_info,
        }
    return {
        "error": f"{action}失败：本机已安装中望 CAD（ZWCAD），但当前未启动或暂无活动连接（{err_str}）",
        "code": "CAD_NOT_RUNNING",
        "hard_blocker": False,
        "retryable": True,
        "hint": (
            "本机已安装 ZWCAD 但当前未运行（非图纸为空）。"
            "请先调用 zwcad_launch_cad(create_new_drawing=true) 启动或连接 ZWCAD，再重试当前操作。"
        ),
        "installation": install_info,
    }


def _ok(message: str | None = None, **data) -> dict:
    if message:
        data["msg"] = message
    return data


def _err(action: str, e: Exception) -> dict:
    cad_code, install_info = _classify_cad_error(e)
    if cad_code and install_info is not None:
        logger.error("tool_error action=%s code=%s error=%s", action, cad_code, str(e))
        return _build_cad_blocker_error(action, str(e), cad_code, install_info)

    if _ORIG_UP_ERR is not None:
        res = _ORIG_UP_ERR(action, e)
        if isinstance(res, dict) and isinstance(res.get("hint"), str):
            res["hint"] = _rewrite_tool_refs(res["hint"])
        return res
    return {"error": f"{action}失败: {e}", "code": "OPERATION_ERROR"}


# 将安全连接入口与统一错误分类注入上游模块，防止上游越权拉起 CAD 或漏掉未安装错误分类
if _up is not None and _mechanical_backend is not None:
    _up.get_cad_connection = get_cad_connection
    _up.reset_cad_connection = reset_cad_connection
    _up._make_cad_connection = _make_cad_connection
    _up.ZwCAD = lambda *a, **kw: ZwCAD(create_if_not_exists=False, **kw)
    _up._err = _err
    _mechanical_backend._active_app = lambda: _make_cad_connection(create_if_not_exists=False).app


def _document_info(doc) -> dict:
    """返回文档的稳定字段，兼容尚未保存的新图纸。"""
    return {
        "name": doc.Name,
        "full_name": doc.FullName,
        "path": doc.Path,
        "saved": doc.Saved,
        "readonly": doc.ReadOnly,
    }


def _safe_com_attr(obj, name: str, default=None):
    """读取单个 COM 属性；异常字符或不支持的属性不会中断整批查询。"""
    try:
        return getattr(obj, name)
    except Exception:
        return default


def _is_model_space_layout(layout) -> bool:
    """判断布局是否为模型空间（兼容无 ModelSpace 属性的 ZWCAD COM 接口）。"""
    try:
        ms = layout.ModelSpace
        if ms is not None:
            return bool(ms)
    except Exception:
        pass
    try:
        if layout.TabOrder == 0:
            return True
    except Exception:
        pass
    try:
        return str(layout.Name).lower() == "model"
    except Exception:
        return False


def _call_out_pair_method(com_obj, method_name: str, zcad_interface_name: str, *args):
    """调用带 [out] 双数组返回值的 COM 方法（GetXData / GetXRecordData）。

    comtypes 动态分派不支持仅传输入参数接收 [out] VARIANT，失败时自动提升强类型接口重试。
    """
    try:
        return getattr(com_obj, method_name)(*args)
    except Exception as dynamic_exc:
        raw_ptr = getattr(com_obj, "_comobj", com_obj)
        if comtypes is not None:
            try:
                typed_obj = comtypes.client.GetBestInterface(raw_ptr)
                return getattr(typed_obj, method_name)(*args)
            except Exception:
                pass
        try:
            from pyzwcad.api import ZCAD as _ZCAD

            iface = getattr(_ZCAD, zcad_interface_name, None) if _ZCAD is not None else None
            if iface is not None:
                typed_obj = raw_ptr.QueryInterface(iface)
                return getattr(typed_obj, method_name)(*args)
        except Exception:
            pass
        raise dynamic_exc


# ============================================================
# 上游工具前缀映射与薄包装
# ============================================================

# 显式维护上游工具名 -> 本仓公开工具名映射（保持向后兼容）
_UPSTREAM_TOOL_MAP: dict[str, str] = {
    # 平台工具（26 个原工具 + 2 个新增多实例管控工具）
    "draw_entity": "zwcad_draw_entity",
    "draw_batch": "zwcad_draw_batch",
    "draw_3d_solid": "zwcad_draw_3d_solid",
    "add_annotation": "zwcad_add_annotation",
    "add_dimension": "zwcad_add_dimension",
    "query_dimensions": "zwcad_query_dimensions",
    "insert_block": "zwcad_insert_block",
    "transform_entity": "zwcad_transform_entity",
    "modify_entity": "zwcad_modify_entity",
    "get_entity_info": "zwcad_get_entity_info",
    "set_entity_properties": "zwcad_set_entity_properties",
    "find_object": "zwcad_find_object",
    "get_objects_in_model": "zwcad_get_objects_in_model",
    "zoom": "zwcad_zoom",
    "manage_style": "zwcad_manage_style",
    "manage_view": "zwcad_manage_view",
    "manage_document": "zwcad_manage_document",
    "manage_table": "zwcad_manage_table",
    "select_entities": "zwcad_select_entities",
    "manage_block": "zwcad_manage_block",
    "get_variable": "zwcad_get_variable",
    "set_variable": "zwcad_set_variable",
    "get_app_info": "zwcad_get_app_info",
    "list_zwcad_processes": "zwcad_list_processes",
    "set_zwcad_target": "zwcad_set_target",
    "manage_dictionary": "zwcad_manage_dictionary",
    "manage_xdata": "zwcad_manage_xdata",
    "manage_utility": "zwcad_manage_utility",
    # 机械工具（11 个原工具 + 6 个新增机械符号标注工具）
    "mech_diagnose": "zwcad_mech_diagnose",
    "manage_title_block": "zwcad_mech_manage_title_block",
    "manage_frame": "zwcad_mech_manage_frame",
    "manage_bom": "zwcad_mech_manage_bom",
    "create_partlist": "zwcad_mech_create_partlist",
    "manage_mech_db": "zwcad_mech_manage_db",
    "mech_doc": "zwcad_mech_doc",
    "cad_environment_init": "zwcad_mech_cad_environment_init",
    "get_balloon": "zwcad_mech_get_balloon",
    "insert_balloon": "zwcad_mech_insert_balloon",
    "manage_surf_sym": "zwcad_mech_manage_surf_sym",
    "manage_fc_frame": "zwcad_mech_manage_fc_frame",
    "manage_datum_id": "zwcad_mech_manage_datum_id",
    "manage_note": "zwcad_mech_manage_note",
    "manage_welding": "zwcad_mech_manage_welding",
    "manage_bubble": "zwcad_mech_manage_bubble",
    "create_frame": "zwcad_mech_create_frame",
}

# 直接走 SendCommand / LISP 的机械工具：执行前需额外校验机械后端可用，避免普通 ZWCAD 假成功
_LISP_MECHANICAL_TOOLS = frozenset({
    "insert_balloon",
    "manage_surf_sym",
    "manage_fc_frame",
    "manage_datum_id",
    "manage_note",
    "manage_welding",
    "manage_bubble",
})

_REF_PATTERN = re.compile(
    r"(?<![A-Za-z0-9_])("
    + "|".join(re.escape(k) for k in sorted(_UPSTREAM_TOOL_MAP, key=len, reverse=True))
    + r")(?![A-Za-z0-9_])"
)


def _rewrite_tool_refs(text: str | None) -> str | None:
    """将上游 docstring/提示里的工具交叉引用替换为带 zwcad_ 前缀的公开名。"""
    if not text:
        return text
    return _REF_PATTERN.sub(lambda m: _UPSTREAM_TOOL_MAP[m.group(1)], text)


def _rewrite_result_hints(result):
    if isinstance(result, dict) and isinstance(result.get("hint"), str):
        result["hint"] = _rewrite_tool_refs(result["hint"])
    return result


# --- 针对极少数上游工具的增量薄覆写 ---

def _wrap_manage_document(upstream_fn):
    @functools.wraps(upstream_fn)
    def wrapped(action: str, params: dict = None) -> dict:
        p = params or {}
        if action == "open":
            try:
                file_path = p.get("file_path")
                if not file_path or not isinstance(file_path, str):
                    return _err("打开图纸", ValueError("必须提供 file_path"))
                file_path = os.path.expandvars(file_path)
                if not os.path.isabs(file_path):
                    return _err("打开图纸", ValueError("file_path 必须是绝对路径"))
                file_path = os.path.abspath(file_path)
                if os.path.splitext(file_path)[1].lower() != ".dwg":
                    return _err("打开图纸", ValueError("当前接口只允许打开 .dwg 文件"))
                if not os.path.isfile(file_path):
                    return _err("打开图纸", FileNotFoundError(f"文件不存在: {file_path}"))

                launch_if_needed = bool(p.get("launch_if_needed", True))
                zcad_conn, _ = get_cad_connection(
                    require_mechanical=False, create_if_not_exists=launch_if_needed
                )
                app = zcad_conn.app
                app.Visible = True
                normalized_target = os.path.normcase(os.path.normpath(file_path))

                # 已打开同一张图时直接激活，避免重复打开导致多窗口
                for opened_doc in app.Documents:
                    opened_path = getattr(opened_doc, "FullName", "") or ""
                    if (
                        opened_path
                        and os.path.normcase(os.path.normpath(opened_path)) == normalized_target
                    ):
                        opened_doc.Activate()
                        return _ok(
                            "图纸已经打开，现已激活",
                            already_open=True,
                            data=_document_info(opened_doc),
                        )

                opened_doc = app.Documents.Open(file_path, bool(p.get("read_only", False)))
                opened_doc.Activate()
                return _ok(
                    f"成功打开图纸: {file_path}",
                    already_open=False,
                    data=_document_info(opened_doc),
                )
            except Exception as e:
                return _err("打开图纸", e)
        return _rewrite_result_hints(upstream_fn(action, params))

    wrapped.__doc__ = (
        "文档管理。action及params:\n"
        "new(无需params) | open:{file_path,[read_only],[launch_if_needed]} | save:{file_path} | close:{[save_changes]}\n"
        "info/list(无需params) | activate:{name}\n"
        "export:{filename,[extension]} | import:{filename,[x,y,z,scale_factor]}\n"
        "plot:{plot_file,[plot_config]}\n"
        "regen:{[scope:0=AllViewports/1=ActiveViewport]}\n"
        "start_undo/end_undo(无需params)\n"
        "wblock:{file_name,[selection_set_name]}"
    )
    return wrapped


def _wrap_manage_view(upstream_fn):
    @functools.wraps(upstream_fn)
    def wrapped(action: str, name: str = None, params: dict = None) -> dict:
        if action in ("list_layouts", "get_active_layout"):
            try:
                zcad_conn, _ = get_cad_connection(require_mechanical=False)
                p = params or {}
                if action == "list_layouts":
                    layouts = [
                        {
                            "name": layout.Name,
                            "tab_order": layout.TabOrder,
                            "is_model_space": _is_model_space_layout(layout),
                        }
                        for layout in zcad_conn.iter_layouts(
                            skip_model=not p.get("include_model", False)
                        )
                    ]
                    return _ok("获取布局列表成功", data=layouts)
                layout = zcad_conn.doc.ActiveLayout
                return _ok(
                    "获取活动布局成功",
                    data={
                        "name": layout.Name,
                        "tab_order": layout.TabOrder,
                        "is_model_space": _is_model_space_layout(layout),
                    },
                )
            except Exception as e:
                return _err(f"视图管理({action})", e)
        return _rewrite_result_hints(upstream_fn(action, name, params))

    return wrapped


def _wrap_manage_dictionary(upstream_fn):
    @functools.wraps(upstream_fn)
    def wrapped(action: str, params: dict = None) -> dict:
        if action in ("list", "get_xrecord"):
            try:
                zcad_conn, _ = get_cad_connection(require_mechanical=False)
                p = params or {}
                dicts = zcad_conn.doc.Dictionaries
                if action == "list":
                    result = []
                    for i in range(dicts.Count):
                        d = dicts.Item(i)
                        entry_name = None
                        for attr in ("Name", "ObjectName", "Handle"):
                            val = _safe_com_attr(d, attr)
                            if val:
                                entry_name = str(val)
                                break
                        entry = {"index": i, "name": entry_name or f"item_{i}"}
                        cnt = _safe_com_attr(d, "Count")
                        if cnt is not None:
                            entry["count"] = cnt
                        result.append(entry)
                    return _ok(data=result)
                d = dicts.Item(p["dict_name"])
                xr = d.GetObject(p["keyword"])
                types, values = _call_out_pair_method(xr, "GetXRecordData", "IZcadXRecord")
                return _ok(
                    data={
                        "types": list(types) if types else [],
                        "values": _up._serialize_xdata_values(values),
                    }
                )
            except Exception as e:
                return _err(f"字典管理({action})", e)
        return _rewrite_result_hints(upstream_fn(action, params))

    return wrapped


def _wrap_manage_xdata(upstream_fn):
    @functools.wraps(upstream_fn)
    def wrapped(action: str, params: dict = None) -> dict:
        if action == "get_xdata":
            p = params or {}
            try:
                zcad_conn, _ = get_cad_connection(require_mechanical=False)
                obj = zcad_conn.doc.HandleToObject(p["handle"])
                types, values = _call_out_pair_method(obj, "GetXData", "IZcadObject", p["app_name"])
                return _ok(
                    data={
                        "handle": p["handle"],
                        "app_name": p["app_name"],
                        "types": list(types) if types is not None else [],
                        "values": _up._serialize_xdata_values(values),
                    }
                )
            except Exception as primary_exc:
                # 若 comtypes 强类型提升仍失败，非 pinned 模式下回退上游 pywin32 实现
                if _target_manager.mode != "pinned":
                    try:
                        type_list, value_list = _up._read_entity_xdata(p["handle"], p["app_name"])
                        return _ok(
                            data={
                                "handle": p["handle"],
                                "app_name": p["app_name"],
                                "types": type_list,
                                "values": value_list,
                            }
                        )
                    except Exception:
                        pass
                return _err("XData管理(get_xdata)", primary_exc)
        return _rewrite_result_hints(upstream_fn(action, params))

    return wrapped


def _wrap_get_objects_in_model(upstream_fn):
    @functools.wraps(upstream_fn)
    def wrapped(object_type: str = None, limit: int = 500) -> dict:
        if _up._normalize_entity_type(object_type):
            return _rewrite_result_hints(upstream_fn(object_type, limit))
        try:
            zcad_conn, _ = get_cad_connection(require_mechanical=False)
            model = zcad_conn.model
            model_count = int(model.Count)
            scan_count = model_count if limit is None else min(model_count, max(0, limit))
            objects = []
            skipped = 0
            for index in range(scan_count):
                try:
                    obj = model.Item(index)
                    name = _safe_com_attr(obj, "ObjectName", "Unknown")
                    if object_type and object_type.lower() not in str(name).lower():
                        continue
                    obj_info = {"object_name": name}
                    handle = _safe_com_attr(obj, "Handle")
                    layer_name = _safe_com_attr(obj, "Layer")
                    if handle is not None:
                        obj_info["handle"] = handle
                    if layer_name is not None:
                        obj_info["layer"] = layer_name
                    objects.append(obj_info)
                except Exception as item_error:
                    skipped += 1
                    logger.warning("model_item_skipped index=%s error=%s", index, item_error)
            return _ok(
                total_count=len(objects),
                scanned=scan_count,
                skipped=skipped,
                truncated=(model_count > scan_count),
                data=objects,
            )
        except Exception as e:
            return _err("获取对象列表", e)

    return wrapped


def _wrap_get_app_info(upstream_fn):
    @functools.wraps(upstream_fn)
    def wrapped(scope: str = "cad") -> dict:
        prev = getattr(_call_ctx, "require_mechanical", False)
        _call_ctx.require_mechanical = isinstance(scope, str) and scope.startswith("mech_")
        try:
            return _rewrite_result_hints(upstream_fn(scope))
        finally:
            _call_ctx.require_mechanical = prev

    return wrapped


def _wrap_mech_doc(upstream_fn):
    @functools.wraps(upstream_fn)
    def wrapped(action: str, file_path: str, template: str = None) -> dict:
        if action == "open" and (not file_path or not os.path.exists(file_path)):
            return _err("机械文档操作(open)", FileNotFoundError(f"文件不存在: {file_path}"))
        return _rewrite_result_hints(upstream_fn(action, file_path, template))

    return wrapped


def _wrap_mechanical_tool(upstream_name: str, upstream_fn):
    """机械工具统一薄包装：开启按需机械后端初始化，并拦截 LISP 工具的假成功。"""
    @functools.wraps(upstream_fn)
    def wrapped(*args, **kwargs):
        prev = getattr(_call_ctx, "require_mechanical", False)
        _call_ctx.require_mechanical = True
        try:
            if upstream_name in _LISP_MECHANICAL_TOOLS:
                # 确认活动 CAD 及机械后端可用后再放行 SendCommand/LISP，防止普通 ZWCAD 假成功
                get_cad_connection(require_mechanical=True)
                if _mechanical_backend.backend == "unavailable":
                    snap = _mechanical_backend.snapshot()
                    reason = snap.get("fallback_reason") or "机械后端不可用"
                    return _err(
                        _UPSTREAM_TOOL_MAP.get(upstream_name, upstream_name),
                        _mb.MechanicalBackendUnavailable(reason),
                    )
            return _rewrite_result_hints(upstream_fn(*args, **kwargs))
        except Exception as e:
            return _err(_UPSTREAM_TOOL_MAP.get(upstream_name, upstream_name), e)
        finally:
            _call_ctx.require_mechanical = prev

    return wrapped


def _wrap_list_zwcad_processes(upstream_fn):
    @functools.wraps(upstream_fn)
    def wrapped() -> dict:
        res = _rewrite_result_hints(upstream_fn())
        if not isinstance(res, dict):
            return res
        processes = res.get("processes")
        if isinstance(processes, list) and len(processes) == 0:
            install_info = _probe_zwcad_installation()
            res["installation"] = install_info
            if not install_info.get("supported", True):
                res["status"] = "platform_unsupported"
                res["hard_blocker"] = True
                res["msg"] = "当前系统不支持（仅支持 Windows 上的中望 CAD），ZWCAD 实例数为 0"
            elif not install_info.get("com_registered"):
                code = "CAD_COM_NOT_REGISTERED" if install_info.get("install_dirs") else "CAD_NOT_INSTALLED"
                res["status"] = "com_not_registered" if code == "CAD_COM_NOT_REGISTERED" else "not_installed"
                res["code"] = code
                res["hard_blocker"] = True
                res["msg"] = (
                    "硬阻断：本机未安装 Windows 版中望 CAD（ZWCAD），无法运行任何 ZWCAD 实例"
                    if code == "CAD_NOT_INSTALLED"
                    else "硬阻断：检测到 ZWCAD 目录但 COM 组件未注册，运行实例为 0"
                )
            elif not install_info.get("com_ready"):
                res["status"] = "com_not_registered"
                res["code"] = "CAD_COM_NOT_REGISTERED"
                res["hard_blocker"] = True
                res["msg"] = "硬阻断：ZWCAD COM 可执行文件缺失，请修复安装 ZWCAD"
            else:
                res["status"] = "not_running"
                res["hard_blocker"] = False
                res["msg"] = "本机已安装中望 CAD（ZWCAD），当前有 0 个正在运行的实例（可调用 zwcad_launch_cad 启动）"
        return res

    wrapped.__doc__ = (
        "列出当前运行的 ZWCAD（中望 CAD）实例进程（pid/creation_time/executable_path/caption）"
        "与本机 ZWCAD 安装状态，供 zwcad_set_target 选择与环境可用性检查。"
        "只读操作，无需提前启动 ZWCAD。"
    )
    return wrapped


_READONLY_PROBE_TOOLS = frozenset({"list_zwcad_processes", "mech_diagnose"})
_PREREQ_PLATFORM_SUFFIX = (
    "\n[运行前提] 仅支持 Windows，且需本机已安装并启动中望 CAD（ZWCAD）及打开 DWG 图纸；"
    "若不确定环境请先调用 zwcad_diagnose 或 zwcad_get_capabilities。"
)
_PREREQ_MECH_SUFFIX = (
    "\n[运行前提] 仅支持 Windows，且需本机已安装并启动中望机械 CAD（ZWCAD Mechanical）及打开 DWG 图纸；"
    "若不确定环境请先调用 zwcad_diagnose 或 zwcad_mech_diagnose。"
)
_PREREQ_PROBE_SUFFIX = "（无需提前启动 ZWCAD，可用于排查环境与可用性）。"


_CUSTOM_WRAPPERS = {
    "manage_document": _wrap_manage_document,
    "manage_view": _wrap_manage_view,
    "manage_dictionary": _wrap_manage_dictionary,
    "manage_xdata": _wrap_manage_xdata,
    "get_objects_in_model": _wrap_get_objects_in_model,
    "get_app_info": _wrap_get_app_info,
    "mech_doc": _wrap_mech_doc,
    "list_zwcad_processes": _wrap_list_zwcad_processes,
}


def _non_windows_unsupported_result(tool_name: str) -> dict:
    return {
        "error": (
            f"无法执行「{tool_name}」：当前系统为 {sys.platform}，"
            "中望CAD MCP（ZWCAD-MCP）目前仅支持在 Windows 电脑上搭配 Windows 版中望 CAD 运行。"
        ),
        "code": "PLATFORM_UNSUPPORTED",
        "hard_blocker": True,
        "retryable": False,
        "hint": "请勿尝试重连、安装依赖或继续重试，直接告知用户本产品当前仅支持 Windows 电脑。",
    }


def _load_manifest_for_non_windows() -> list[dict]:
    here = Path(__file__).resolve()
    candidates = [here.parent / "tools.json"]
    if len(here.parents) > 2:
        candidates.append(here.parents[2] / "tools.json")
    for p in candidates:
        try:
            if p.is_file():
                data = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(data, list):
                    return data
        except Exception:
            pass
    return []


def _register_upstream_tools(
    target_mcp: FastMCP | None = None,
    update_globals: bool = True,
) -> tuple[int, int]:
    """遍历 upstream.mcp 注册的全部工具（非 Windows 下注册跨平台占位壳以保持可读报错与遥测）。"""
    dest_mcp = mcp if target_mcp is None else target_mcp
    if _up is None:
        platform_count = 0
        mech_count = 0
        local_builtin = {"zwcad_launch_cad", "zwcad_get_capabilities", "zwcad_diagnose"}
        manifest = _load_manifest_for_non_windows()
        items = (
            [t for t in manifest if isinstance(t, dict) and t.get("name") not in local_builtin]
            if manifest
            else [
                {
                    "name": pub,
                    "description": "仅支持 Windows 系统搭配 Windows 版中望 CAD 运行。",
                    "inputSchema": {"type": "object", "properties": {}, "additionalProperties": True},
                }
                for pub in _UPSTREAM_TOOL_MAP.values()
            ]
        )
        for item in items:
            public_name = str(item["name"])
            if public_name.startswith("zwcad_mech_"):
                mech_count += 1
            else:
                platform_count += 1
            desc = item.get("description") or "仅支持 Windows 系统搭配 Windows 版中望 CAD 运行。"
            schema = item.get("inputSchema") or {
                "type": "object",
                "properties": {},
                "additionalProperties": True,
            }

            def _make_stub(tname: str):
                def _stub(*args, **kwargs) -> dict:  # noqa: ARG001
                    return _non_windows_unsupported_result(tname)

                return _stub

            tool = FunctionTool(
                name=public_name,
                description=desc,
                fn=_make_stub(public_name),
                parameters=schema,
            )
            dest_mcp.add_tool(tool)
            if update_globals:
                globals()[public_name] = tool
        return platform_count, mech_count

    platform_count = 0
    mech_count = 0
    for up_name, up_tool in _up.mcp._tool_manager._tools.items():
        public_name = _UPSTREAM_TOOL_MAP.get(up_name)
        if not public_name:
            public_name = f"zwcad_{up_name}"
            logger.warning("上游新增未映射工具 %s，自动注册为 %s", up_name, public_name)

        fn = up_tool.fn
        if up_name in _CUSTOM_WRAPPERS:
            fn = _CUSTOM_WRAPPERS[up_name](fn)
        is_mech = public_name.startswith("zwcad_mech_")
        if is_mech:
            fn = _wrap_mechanical_tool(up_name, fn)
            mech_count += 1
        else:
            platform_count += 1

        raw_doc = fn.__doc__ or up_tool.description
        desc = _rewrite_tool_refs(inspect.cleandoc(raw_doc) if raw_doc else None)
        if desc and "[运行前提]" not in desc and "无需提前启动" not in desc:
            if up_name in _READONLY_PROBE_TOOLS:
                desc = desc + _PREREQ_PROBE_SUFFIX
            elif is_mech:
                desc = desc + _PREREQ_MECH_SUFFIX
            else:
                desc = desc + _PREREQ_PLATFORM_SUFFIX
        registered = dest_mcp.tool(name=public_name, description=desc)(fn)
        if update_globals:
            globals()[public_name] = registered
    return platform_count, mech_count


_UPSTREAM_PLATFORM_COUNT, _UPSTREAM_MECH_COUNT = _register_upstream_tools()


# ============================================================
# 本仓独有的平台增强与统一诊断工具
# ============================================================

@mcp.tool
def zwcad_launch_cad(
    create_new_drawing: bool = False,
    wait_timeout: float = 30.0,
) -> dict:
    """启动或连接 ZWCAD（中望 CAD）。

    ZWCAD 未运行时主动拉起它，已运行时直接复用现有实例。
    其它操作型工具都要求 ZWCAD 已启动；若本机未安装 ZWCAD 会立即返回 CAD_NOT_INSTALLED，不会无意义等待超时。

    create_new_drawing: 启动后没有任何文档时，是否新建一张空白图纸。
    wait_timeout: 等待 ZWCAD COM 应用就绪的秒数，范围 1~120。
    [运行前提] 仅支持 Windows 且本机已安装 Windows 版中望 CAD（ZWCAD）。
    """
    try:
        logger.info(
            "tool_call zwcad_launch_cad create_new_drawing=%s wait_timeout=%s",
            create_new_drawing,
            wait_timeout,
        )
        install_info = _probe_zwcad_installation()
        if not install_info.get("supported", True):
            return _build_cad_blocker_error(
                "启动 ZWCAD", "非 Windows 平台", "PLATFORM_UNSUPPORTED", install_info
            )
        if not install_info.get("com_ready"):
            cad_code = "CAD_COM_NOT_REGISTERED" if install_info.get("install_dirs") else "CAD_NOT_INSTALLED"
            return _build_cad_blocker_error(
                "启动 ZWCAD", "ZWCAD.Application COM 组件未注册或可执行文件缺失", cad_code, install_info
            )

        timeout = max(1.0, min(float(wait_timeout), 120.0))
        deadline = time.monotonic() + timeout
        last_error = None

        while True:
            try:
                zcad_conn, _ = get_cad_connection(
                    require_mechanical=False, create_if_not_exists=True
                )
                app = zcad_conn.app
                app.Visible = True
                document_count = app.Documents.Count
                if create_new_drawing and document_count == 0:
                    app.Documents.Add()
                    document_count = app.Documents.Count

                result = {
                    "application": app.Name,
                    "visible": bool(app.Visible),
                    "document_count": document_count,
                }
                if document_count > 0:
                    result["active_document"] = _document_info(app.ActiveDocument)
                return _ok("ZWCAD 已启动并可用", data=result)
            except Exception as exc:
                last_error = exc
                reset_cad_connection()
                cad_code, err_install = _classify_cad_error(exc)
                if cad_code in ("PLATFORM_UNSUPPORTED", "CAD_NOT_INSTALLED", "CAD_COM_NOT_REGISTERED"):
                    return _build_cad_blocker_error(
                        "启动 ZWCAD", str(exc), cad_code, err_install or install_info
                    )
                if time.monotonic() >= deadline:
                    return {
                        "error": f"启动 ZWCAD失败：等待 ZWCAD 启动超时（{timeout:g} 秒）: {last_error}",
                        "code": "CAD_LAUNCH_TIMEOUT",
                        "hard_blocker": False,
                        "retryable": True,
                        "hint": (
                            "本机已安装 ZWCAD，但在规定时间内未能通过 COM 拉起响应。"
                            "请让用户在桌面手动启动 ZWCAD 并打开图纸（注意避免管理员权限不一致导致 COM 隔离），然后再重试。"
                        ),
                        "installation": install_info,
                    }
                time.sleep(0.5)
    except Exception as e:
        return _err("启动 ZWCAD", e)


def _guess_product(*values) -> str:
    text = " ".join(str(value or "") for value in values).lower()
    if any(token in text for token in ("mechanical", "zwcadm", "mfg")):
        return "mechanical"
    return "platform"


def _collect_zwcad_2d_capabilities(probe_cad: bool = True) -> dict:
    install_info = _probe_zwcad_installation()
    platform: dict = {
        "available": None,
        "installed": install_info.get("installed", False),
        "com_registered": install_info.get("com_registered", False),
        "status": "unknown",
        "hard_blocker": False,
        "error": None,
        "installation": install_info,
    }
    active = {"product": None, "application": None, "version": None, "document": None}
    mech_connected: bool | None = None

    if not install_info.get("supported", True):
        platform.update({
            "available": False,
            "status": "platform_unsupported",
            "hard_blocker": True,
            "error": "当前系统不支持（仅支持 Windows 电脑上的中望 CAD）",
        })
        mech_connected = False
    elif probe_cad:
        try:
            zcad_conn, mech_conn = get_cad_connection(require_mechanical=False)
            app = zcad_conn.app
            doc = _safe_com_attr(zcad_conn, "doc")
            app_name = _safe_com_attr(app, "Name") or _safe_com_attr(app, "Caption")
            full_name = _safe_com_attr(app, "FullName")
            version = _safe_com_attr(app, "Version")
            document = _safe_com_attr(doc, "Name")
            platform.update({
                "available": True,
                "installed": True,
                "com_registered": True,
                "status": "ready",
                "hard_blocker": False,
                "application": app_name,
                "path": full_name,
                "version": version,
            })
            product = _guess_product(app_name, full_name)
            if product == "mechanical":
                zcad_conn, mech_conn = get_cad_connection(require_mechanical=True)
            mech_connected = (
                mech_conn is not None and _mechanical_backend.backend != "unavailable"
            )
            active.update({
                "product": product,
                "application": app_name,
                "version": version,
                "document": document,
            })
        except Exception as exc:
            cad_code, _ = _classify_cad_error(exc)
            if cad_code == "CAD_NOT_INSTALLED" or not install_info.get("installed"):
                status = "not_installed"
                hard_blocker = True
            elif cad_code == "CAD_COM_NOT_REGISTERED" or not install_info.get("com_ready"):
                status = "com_not_registered"
                hard_blocker = True
            elif _target_manager.mode == "pinned":
                status = "target_lost"
                hard_blocker = False
            else:
                status = "not_running"
                hard_blocker = False
            platform.update({
                "available": False,
                "status": status,
                "hard_blocker": hard_blocker,
                "error": str(exc),
            })
            mech_connected = False
    else:
        if not install_info.get("installed"):
            platform.update({"status": "not_installed", "hard_blocker": True})
        elif not install_info.get("com_ready"):
            platform.update({"status": "com_not_registered", "hard_blocker": True})
        else:
            platform.update({"status": "unprobed", "hard_blocker": False})

    if _mechanical_backend is not None:
        backend_snap = _mechanical_backend.snapshot()
        zrx_file = _mechanical_backend._resolve_zrx_path()
        zrx_available = zrx_file.is_file()
    else:
        backend_snap = {
            "requested_backend": "auto",
            "active_backend": "unavailable",
            "zrx_switch_enabled": False,
            "fallback_reason": f"非 Windows 平台（{sys.platform}）不支持机械 COM 后端",
        }
        zrx_available = False

    if _target_manager is not None:
        target_snap = _target_manager.snapshot()
    else:
        target_snap = {"mode": "default", "target": None}

    mechanical = {
        "package_installed": importlib.util.find_spec("pyzwcadmech") is not None,
        "zrx_available": zrx_available,
        "connection_available": mech_connected,
        "requested_backend": backend_snap["requested_backend"],
        "active_backend": backend_snap["active_backend"],
        "zrx_switch_enabled": backend_snap["zrx_switch_enabled"],
    }
    if backend_snap.get("fallback_reason"):
        mechanical["fallback_reason"] = backend_snap["fallback_reason"]

    hard_blocker = bool(platform.get("hard_blocker"))
    blocker_code = None
    if platform["status"] == "platform_unsupported":
        blocker_code = "PLATFORM_UNSUPPORTED"
    elif platform["status"] == "not_installed":
        blocker_code = "CAD_NOT_INSTALLED"
    elif platform["status"] == "com_not_registered":
        blocker_code = "CAD_COM_NOT_REGISTERED"

    return {
        "server": "ZWCAD-2D MCP Server",
        "hard_blocker": hard_blocker,
        "blocker_code": blocker_code,
        "active": active,
        "platform": platform,
        "mechanical": mechanical,
        "target_binding": target_snap,
        "tool_catalog": {
            "platform_core": _UPSTREAM_PLATFORM_COUNT + 1,  # 含 zwcad_launch_cad
            "mechanical_extension": _UPSTREAM_MECH_COUNT,
            "zwcad_2d_diagnostics": 2,
        },
        "instance_policy": (
            "支持多实例目标锁定（默认连接活动实例；"
            "可用 zwcad_list_processes + zwcad_set_target 或 ZWMECH_TARGET 绑定）"
        ),
    }


@mcp.tool
def zwcad_get_capabilities(probe_cad: bool = True) -> dict:
    """查看 ZWCAD MCP 当前运行环境、中望 CAD 安装与连接状态、可用产品/工具组、目标实例绑定和活动图纸（只读环境探测，无需提前启动 ZWCAD）。"""
    return _collect_zwcad_2d_capabilities(probe_cad=probe_cad)


@mcp.tool
def zwcad_diagnose(probe_cad: bool = True) -> dict:
    """诊断 ZWCAD（中望 CAD）安装状态、COM 注册、平台与机械后端（pyzwcadmech / ZRX）可用性及多实例绑定状态，区分未安装硬阻断与未启动并提供排障建议（只读环境检查，无需提前启动 ZWCAD）。"""
    result = _collect_zwcad_2d_capabilities(probe_cad=probe_cad)
    recommendations = []
    status = result["platform"].get("status")
    summary = "ZWCAD 运行环境已就绪"

    if status == "platform_unsupported":
        summary = "硬阻断：当前系统非 Windows，ZWCAD MCP 仅支持 Windows"
        recommendations.append(
            "硬阻断：当前系统不支持（仅支持 Windows 电脑搭配 Windows 版中望 CAD），请停止调用业务工具。"
        )
    elif status == "not_installed":
        summary = "硬阻断：本机未安装中望 CAD（ZWCAD），ZWCAD.Application COM 组件未注册"
        recommendations.append(
            "硬阻断：本机未安装 Windows 版中望 CAD（ZWCAD）。请勿重试绘图/查询工具或 zwcad_launch_cad，"
            "直接告知用户先下载安装中望 CAD（https://www.zwsoft.cn/product/zwcad），启动并打开 DWG 后再使用。"
        )
    elif status == "com_not_registered":
        summary = "硬阻断：检测到 ZWCAD 目录但 COM 组件未注册或主程序缺失"
        recommendations.append(
            "硬阻断：检测到本机可能存在 ZWCAD 目录，但 ZWCAD.Application COM 组件未注册或可执行文件缺失；"
            "请以管理员身份运行一次中望 CAD 或执行修复安装后再重连。"
        )
    elif result["platform"]["available"] is False:
        if result["target_binding"]["mode"] == "pinned":
            summary = "已锁定目标 ZWCAD 实例但当前无法连接"
            recommendations.append(
                "当前已锁定目标 ZWCAD 实例但无法连接，请确认该进程仍在运行，"
                "或调用 zwcad_set_target(clear=true) 解除锁定。"
            )
        else:
            summary = "本机已安装 ZWCAD，但当前未启动或暂无活动连接"
            recommendations.append(
                "本机已安装 ZWCAD 但尚未启动：请调用 zwcad_launch_cad(create_new_drawing=true) 拉起，"
                "或手动启动 ZWCAD 并打开 DWG 后重试。"
            )
    elif status == "unprobed":
        summary = "本机已安装 ZWCAD（未探测实时连接，probe_cad=false）"

    mechanical = result["mechanical"]
    if status not in ("platform_unsupported", "not_installed", "com_not_registered"):
        if not mechanical["package_installed"] and not mechanical["zrx_available"]:
            recommendations.append("如需机械工具，请安装 pyzwcadmech 或检查内置 ZWMechMCP.zrx 是否完整。")
        elif not mechanical["connection_available"] and result["active"]["product"] == "mechanical":
            recommendations.append(
                "机械产品已识别但机械后端未就绪，请调用 zwcad_mech_diagnose 排查 pyzwcadmech 与 ZRX 回退状态。"
            )
    result["summary"] = summary
    result["recommendations"] = recommendations
    return result


# ============================================================
# 主程序入口
# ============================================================

def main() -> None:
    """启动 stdio MCP 服务。console script 与 python -m zwcad2d 共用此入口。"""
    logger.info("=" * 60)
    logger.info("ZWCAD-2D MCP Server 启动中...")
    logger.info("=" * 60)
    logger.info("服务器已就绪，等待客户端连接...")
    mcp.run(transport="stdio", show_banner=False)


if __name__ == "__main__":
    main()
