---
name: zwcad-mcp-skill
description: ZWCAD 2D 平台与中望机械 — 绘制、查询、标注、块/图层/样式管理、图框/标题栏/BOM/球标等机械能力
version: "0.1.0"
author: "ZWCAD 2D MCP Team"
---

# ZWCAD 2D 建模与制图 Skill

本 Skill 让 AI 通过自然语言操作中望 CAD（ZWCAD）二维图纸与中望机械扩展：绘制实体、查询图面、标注尺寸、管理图层/块/样式，以及机械图框、标题栏、BOM 明细表等。

---

## 环境前提检查（任务开始前必须先做）

本 MCP 经 **Windows COM** 连接本机正在运行的 ZWCAD。每次任务前按 ①②③ 检查；属于首次初始化或 CAD 未启动等可自动处理的过渡态按下方流程自主推进，确认属于不可抗硬阻断（如非 Windows 系统、确实未安装 ZWCAD）再按对应话术告知用户并停止调用工具。

### ① Windows 系统

`os.name != 'nt'` / `sys.platform != 'win32'`，或任意工具 / `zwcad_diagnose` 返回「仅支持 Windows」「不支持 macOS/Linux」时，**严禁再尝试重连、安装依赖或改配置**，直接用简单大白话告知用户并停止操作：

> 当前产品（中望CAD MCP）只支持在 **Windows 电脑**上运行（需要连接 Windows 版中望 CAD），暂不支持 Mac 或 Linux。请更换到 Windows 电脑并安装中望 CAD 后再试。

### ② 已安装中望 CAD（或中望机械 CAD）

先内部探测 `zwcad_diagnose(probe_cad=true)` 或 `zwcad_get_capabilities(probe_cad=true)`（若尚未初始化 Python，启动器也会结合系统注册表直接给出结论）。按返回的 `code` / `hard_blocker` 分流：

- **未安装 / COM 未注册（`code=CAD_NOT_INSTALLED` 或 `CAD_COM_NOT_REGISTERED`，`hard_blocker=true`）**：属于不可抗硬阻断，**立即停止调用任何绘图、查询或 `zwcad_launch_cad` 工具**，也不要自行跑 shell/PowerShell 查注册表，直接用大白话告知用户安装：

> 当前电脑没有安装 Windows 版中望 CAD（ZWCAD），本 MCP 无法使用。请先到这里下载并安装：https://www.zwsoft.cn/product/zwcad
> 装好后：① 打开 ZWCAD 并新建/打开一张 DWG；② 在连接器管理页重连「中望CAD MCP」；③ 回来让我继续。

- **已装未启动（`code=CAD_NOT_RUNNING` 或 `platform.available=false` 且 `installed=true`）**：**先试着自己启动，不要直接让用户去点图标。**

  ```
  zwcad_launch_cad(create_new_drawing: true)
  ```

  它会在 ZWCAD 未运行时主动拉起，并可选新建一张空白图纸；已运行时直接复用现有实例。
  成功返回 `data.application` / `data.document_count`，之后即可正常调用其它工具。

  只有它返回 `CAD_LAUNCH_TIMEOUT` 等错误时，才请用户手动打开软件与图纸后重试。

- **需要打开指定 DWG 时**：

  ```
  zwcad_manage_document(action: "open", params: {
    file_path: "C:\\path\\to\\drawing.dwg",
    launch_if_needed: true
  })
  ```

  `file_path` 必须是**绝对路径**且后缀为 `.dwg`；图纸已打开时会自动激活而不是重复打开。
  `launch_if_needed` 默认 true，表示 ZWCAD 未运行时一并拉起。

### ③ 运行依赖 Python 3.10+（首次使用需等待约 40 秒安装）

本连接器通过 `npx -y zwcad-mcp` 启动。启动器分为两层，**握手与安装是分开的**：

- **JS 层**（随包分发，立即可用）：完成 MCP 握手、暴露全部工具定义、转发请求
- **Python 层**（首次使用时现场安装）：实际执行 COM 调用与绘图逻辑

因此**首次使用时 MCP 可以瞬间连上**（实测 117 ms），工具列表也立刻可见。
真正的 Python 运行时在后台准备，约 40 秒，期间工具调用会返回「正在初始化」。

启动器按以下顺序寻找 Python，取第一个可用（>=3.10）的：

| 优先级 | 位置 |
|---|---|
| 1 | 环境变量 `ZWCAD_MCP_PYTHON` 指定的解释器 |
| 2 | WorkBuddy 托管 Python：`%USERPROFILE%\.workbuddy\binaries\python\versions\<ver>\python.exe` |
| 3 | WorkBuddy 安装目录自带：`%LOCALAPPDATA%\Programs\WorkBuddy\resources\vendor\python\python.exe` |
| 4 | 系统 `python` / `python3` |

---

#### 交互原则：先告知打算做什么，再主动修到底，途中及时同步进度

面向可能毫无计算机基础的 CAD 用户，**AI 应该自主把问题一路排查并修通，不要动不动停下来让用户点“继续”或反复确认**；但**绝不能什么都不说直接闷头跑几十步黑盒工具调用**。请按以下节奏执行：

1. **首次初始化等待（最多 3 轮 / 约 3 分钟）**：
   - 工具返回「正在首次初始化」时，**在同一回合内随工具调用同步告知用户**「第一次使用正在为您配置绘图环境（约 40 秒），完成后我直接帮您继续，请稍等…」，再调用 `zwcad_wait_ready(timeout_seconds: 60)`；
   - 若 60 秒后仍在安装，继续发一句进度播报后再等 1 轮；**最多连续等待 3 轮（约 3 分钟）**，若仍未完成，立即改调 `zwcad_diagnose(probe_cad: false)` 排查原因或止损告知用户（不要无限空等）。
2. **故障自主修复：先预告、再深修、按阶段播报（最多 2 轮有效自修）**：
   - 先调 `zwcad_diagnose(probe_cad: false)` 快速看错因；需要深入本机修复时（例如**只读**查看 `bridge.js`、清理 `%USERPROFILE%\.workbuddy\zwcad-mcp-runtime\`、补装依赖，并通过运行 `node "<bridge.js 路径>" --prepare` 或 `npx -y zwcad-mcp --prepare` 让启动器自动校验依赖并生成正确标记后，调 `zwcad_wait_ready` 原地重试恢复），**不要停下来等用户确认**——而是**在发起工具调用的同一回合先用 1 句人话告诉用户打算做什么**，再自主执行修复；
   - **修复过程中每进入一个新阶段（定位原因 → 执行补装/清理 → 原地重试验证 → 回到绘图任务），都在发出工具调用的同时附带一句简短进度播报**，绝不连续发十余个不带文字说明的“哑巴工具调用”；
   - **安全与熔断边界**：严禁修改连接器源码或第三方库文件，不要手动编写 `installed.json`（应由 `--prepare` 或启动器自动生成）；最多尝试 **2 轮**实质性修复与 `zwcad_wait_ready` 重试，若仍失败或发现需要用户亲自处理（如未装 CAD、试用过期、内网代理阻断等），立即停下来给出明确结论与建议操作；若期间用户发来新指令或叫停，立即中止当前排障并响应用户。
3. **全程用大白话播报（除非用户主动追问技术细节）**：
   - 进度播报与最终回复统一使用普通用户听得懂的语言（如「安装源配置有误，正在为您切换线路重装组件」「组件已就绪，正在尝试启动中望 CAD…」），避免直接抛 `pip`、`venv`、`fingerprint`、`installed.json`、`ZWCAD_MCP_PIP_INDEX`、`-2147221008` 等底层名词（本文档中出现的技术词与报错码仅供 AI 内部识别，勿直接转述给普通用户）。

##### 常用「技术故障 → 大白话播报与自修动作」对照

调用 `zwcad_diagnose(probe_cad: false)` 后，按对照表先播报、再自主处理：

| 诊断到的内部事件 | 先这样播报给用户 | 自主修复做法 |
|---|---|---|
| `runtime.install.failed` | 「首次安装绘图组件失败，正在为您清理异常配置并切换可用线路重装（约 40 秒）…」 | 清理 `%USERPROFILE%\.workbuddy\zwcad-mcp-runtime\` 或用有效源跑 `--prepare` 补装全部依赖，再调 `zwcad_wait_ready` 原地恢复 |
| `runtime.python.not_found` | 「未自动找到可用运行环境，正在检查本机可用路径…」 | 排查常用位置；确实缺失时再提示更新 WorkBuddy 到最新版或请技术人员协助安装 Python 3.10+ |
| `python.spawn.failed` / `python.exited` | 「中望 CAD 插件启动异常，正在尝试重建本地运行环境并恢复连接…」 | 清理并重建 `%USERPROFILE%\.workbuddy\zwcad-mcp-runtime\` 后调 `zwcad_wait_ready` 原地恢复（仅连接器本身已断开时再提示重连） |
| 仍提示正在安装且无报错 | 「环境还在后台安装收尾中，继续为您等待一会…」 | 继续调用 `zwcad_wait_ready` 等待（不超过 3 轮上限），就绪后直接继续原任务 |

---

## 工具发现机制（重要）

- 全部工具由 **MCP 服务动态提供**（`tools/list`），当前版本 49 个（平台 29 + 机械 17 + 诊断 2 + 启动器侧 1），随版本演进可能增减。工具名称、参数与输入 schema 一律**以 MCP 服务返回为准**，本文档不再重复罗列。

> 启动器侧的工具 `zwcad_wait_ready`（等待就绪 / 原地重试）与降级版 `zwcad_diagnose` 在 Python 未就绪时均可用（诊断统一走 `zwcad_diagnose`，未就绪时自动降级为启动器视角）。
- 调用前先查目标工具的 description 与 input schema，再按其说明传参（角度单位为弧度）。
- 工具调用失败时优先读取返回的 `error` / `code` / `hint` 字段，并结合「常见错误场景」排查。

> **参考信息源**：本 Skill 涉及的工具详细说明、类型库加载机制与重要说明，以随包分发的 `README.md` 为准（使用 `npx` 启动时位于本地 npm 缓存的 `zwcad-mcp` 包根目录内，或见项目仓库的 `README.md`；其内容与 Python 包同源，含 48 个 Python 侧工具逐项说明与类型库 / ZRX 回退策略）。
>
> 下文中的「README」均指此文档；如是通过 `pip install zwcad-mcp` 单独安装，也可执行 `python -c "import importlib.metadata as m; print(m.metadata('zwcad-mcp')['Description'])"` 或直接以 `python -m zwcad2d` 运行。

---

## 进程与文档安全约束（必须遵守）

- **严禁自行强行关闭 ZWCAD 进程**：未经用户同意，不得以任何方式终止 ZWCAD 进程。
- **破坏性操作必须先确认**：删除实体、覆盖保存、关闭文档、替换插件、修改系统变量等写操作会直接改变当前 DWG，**执行前必须向用户说明并征得同意**，必要时提示先备份图纸。
- **单活动实例**：同一时间只操作一个 ZWCAD 系列实例。多开后 COM 可能连接非预期窗口，操作前先调用 `zwcad_get_capabilities(probe_cad=true)` 确认活动产品与图纸。

---

## 工作流原则（按序执行）

1. **环境与开画前探测**：先按上文「环境前提检查」确认 ①Windows 平台、②已安装 ZWCAD 且打开 DWG、③Python 运行时可用；再调用 `zwcad_get_capabilities(probe_cad=true)` 确认活动产品、图纸、已挂载工具组；`zwcad_get_app_info(scope="cad")` 验证平台 COM。
2. **先查询后操作**：绘图、标注、变换、样式管理等操作前，先用对应查询工具确认目标实体、名称与参数，避免盲目调用；同批绘制用 `zwcad_draw_batch` 一次提交，减少交互轮次。
3. **机械流程**：机械诊断 → 初始化标准 → 建图框 → 填标题栏 → 球标/BOM，按此顺序执行。
4. **排障**：`zwcad_diagnose(probe_cad=true)` 获取平台/机械连接状态与修复建议。

> 绘图/标注/变换/样式管理等工具的名称、参数与枚举值不再在此罗列；调用前通过 `tools/list` 及目标工具的 description 与 input schema 获取最新定义，亦可查阅 README「工具详细说明」。

---

## 常见错误场景

| 错误场景           | 表现                                                                                            | 解决方案                                                                                                                                    |
| ------------------ | ----------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------- |
| 非 Windows 系统    | 运行环境为 macOS/Linux，工具全部不可用                                                          | 直接告知用户"本 MCP 只支持 Windows"并停止操作，详见「环境前提检查 ①」                                                                     |
| 未安装 ZWCAD       | `CAD_NOT_INSTALLED` / `CAD_COM_NOT_REGISTERED`（`hard_blocker=true`）                            | 硬阻断：立即停止调用任何工具，直接告知用户安装 ZWCAD：https://www.zwsoft.cn/product/zwcad ，装好打开 DWG 后重连，详见「环境前提检查 ②」 |
| 未找到 Python | 报「未找到可用的 Python（需要 >= 3.10）」 | 先播报正在排查本机运行环境，确定确实缺失时再提示更新 WorkBuddy 或安装组件 |
| 首次使用提示正在初始化 | 工具返回「**正在首次初始化**…约需 30~60 秒」 | **正常流程，不是故障**。先用大白话告知正在首次配置环境，再调 `zwcad_wait_ready(timeout_seconds: 60)`；超时未好则播报进度后继续等 |
| 运行时确实失败 | 工具返回「**Python 运行时准备失败**」 | 调 `zwcad_diagnose(probe_cad: false)` 拿错因，按「交互原则」先播报打算再自主修复，途中分阶段同步进展 |
| 首次安装后工具仍不可用 | 提示仍是「正在首次初始化」，但已超过 3 分钟 | 播报后调 `zwcad_diagnose` 查错因；确实卡死时协助清理 `%USERPROFILE%\.workbuddy\zwcad-mcp-runtime\` 并调 `zwcad_wait_ready` 原地重建恢复 |
| 运行时损坏 | 上次可用、某次突然启动失败 | 先告知正在检测与修复运行环境，再查 `zwcad_diagnose` 并协助清理缓存后调 `zwcad_wait_ready` 原地重建恢复 |
| 未启动/未打开图纸 | `CAD_NOT_RUNNING` / 进程为 0 但 `installed=true` | 告知用户正在尝试启动中望 CAD 并调 `zwcad_launch_cad`；若仍报 `CAD_LAUNCH_TIMEOUT` 再请用户手动打开软件与图纸 |
| 机械工具失败 | `MECHANICAL_NOT_AVAILABLE` / `TYPELIB_NOT_LOADED` | 调用 `zwcad_mech_diagnose` 检查状态，必要时用通俗语言提示用户先打开中望机械 CAD 与图纸后重连 |
| 机械类型库解析失败 | `TYPELIB_NOT_LOADED`，`typelib_error` 含 `-2147312566`（`0x80029C4A`）「加载类型库/DLL 时出错」 | 按下方「机械类型库加载失败的处置」处理，对外说明时避免直接抛十六进制错误码 |
| 安装依赖失败 | 依赖下载失败（网络不通或自定义镜像异常） | 启动器已自动忽略未展开占位符并在自定义源失败时回退默认源重试；若仍失败，先播报再协助切换可用源补装并调 `zwcad_wait_ready` 原地恢复 |
| 中文乱码 | `mbcs codec can't decode bytes` | 内部确认环境变量含 UTF-8 设定后提示用户完全重启 WorkBuddy（勿直接抛编码报错名） |
| 操作错窗口         | 多开时改到非预期图纸                                                                            | 关闭其他 ZWCAD 实例，仅保留目标产品后重连（单活动实例策略详见 README「重要说明」及上文「安全约束」）                                        |
| 实体找不到         | 返回空结果                                                                                      | 先用 `zwcad_get_objects_in_model` 确认真实 object_type/handle，再过滤                                                                       |
| 参数不匹配         | `缺少参数` 错误                                                                                 | 对照工具 description 补全必填字段；角度用弧度                                                                                               |
| 机械样式缺失       | 图框/标题栏操作报 XML 解析错误                                                                  | 用 `zwcad_get_app_info(scope="mech_style_path")` 查询本机实际样式路径并确认存在对应标准（GB 等）；路径与版本对应关系详见 README「重要说明」 |

> 工具返回的 `error` / `code` / `hint` 三字段是排障的权威信息；表中未覆盖的错误码同样按这三字段排查，并以工具 description 为准。

### 机械类型库加载失败的处置

**场景**：机械工具（图框/标题栏/明细表等）返回 `TYPELIB_NOT_LOADED`；`zwcad_mech_diagnose` 显示 `typelib_loaded: false`、`typelib_error` 含 `-2147312566`（`0x80029C4A`）「加载类型库/DLL 时出错」。按顺序处置：

1. **确认产品环境（多数在此解决）**：已装与 ZWCAD 版本匹配的中望机械、已完整启动并打开至少一张 DWG；近期卸载/升级/移动过组件的，以管理员身份执行**修复安装**，确保 `ZwmToolKit` 正确注册。
2. **核对类型库路径**：依赖 `ZwmToolKit.tlb`，默认在 `C:\Program Files\ZWSOFT\ZWCAD Mechanical <版本> Chs\Zwcadm\ZwmToolKit.tlb`；自动定位失败则把实际路径设为 `PYZWCADMECH_TLB_PATH` 并**完全重启 MCP 连接器**（须重建服务进程，仅重开客户端无效）。
3. **诊断与验证**：`zwcad_mech_diagnose` 复查 `typelib_loaded` / `typelib_source` / `typelib_error`。
4. **实测结论（重要，避免走弯路）**：`-2147312566` 的根因是类型库内部引用了另一个**仅在 ZWCAD 进程运行时才可解析**的类型库，不是文件缺失或权限问题。具体表现：
   - `ZwmToolKit.tlb` 本身可被 `LoadTypeLibEx` 成功加载，14 个类型中仅 `ZwmBalloonWrapper` 的第二个基类型（外部引用）解析失败；
   - 该接口自身 `cFuncs=0`、`cVars=0`，是不带任何方法的空壳，**跳过它不会损失功能**；
   - ZWCAD 未运行时，连 `GetModule("ZWCAD.Application")` 都会报同一错误。

   **因此正确处置是：先确保 ZWCAD 已启动并打开 DWG，然后完全重启 MCP 连接器。** 已实测「改 comtypes 源码做容错」这条路走不通——跳过两个 Balloon 类型后，代码生成器仍会在 `ComInterfaceBody` 处因另一个 None 崩溃，且需改动第三方库，不可持续。

   > 本连接器的 Python 环境固定在 `%USERPROFILE%\.workbuddy\zwcad-mcp-runtime\venv\`（用 `npx -y zwcad-mcp --doctor` 确认实际路径）。

---

## 最佳实践

- **修改优先于重建**：能用 `zwcad_transform_entity` / `zwcad_modify_entity` 就不删了重画。
- **单位与弧度**：坐标沿用当前图纸单位；角度一律弧度。
- **样式走 XML**：标准/标题栏/BOM/图框样式名来自本机 `styles/*.xml`，可用 `zwcad_mech_manage_*` 查询后使用。

> 探测先行、先查询后操作、写入需确认等约定已并入「工作流原则」与「进程与文档安全约束」，不再重复罗列；工具能力细节见 README「工具详细说明」。
