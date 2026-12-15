# Sci-Fi Megastructure · 科幻巨构

A Codex skill for designing and reviewing photorealistic Blender megastructures. Includes a standalone Python render supervisor for macOS and Linux.

从参考图、视频或文字设定开始，先推导承力结构、比例和工作方式，再用 Blender Cycles 与 AgX 检查材质和光影。每轮只看 2–3 张固定机位静帧，最多 3 轮。可单独使用内存监控脚本。

[Skill 指令](SKILL.md) · [独立提示词](examples/prompt.zh-CN.md) · [渲染指南](references/rendering.md) · [《领航员》三轮复盘](references/navigator.md)

## 安装与调用

将仓库放进 Codex 的技能目录。若已安装本地版本，先保留自己的修改和案例素材，避免覆盖。

```bash
git clone https://github.com/mactive/sci-fi-megastructure.git "${CODEX_HOME:-$HOME/.codex}/skills/sci-fi-megastructure"
```

在新会话里描述设施的用途、环境、工作状态和需要保留的约束。可以这样写。

> 用 $sci-fi-megastructure 设计一座冰面升降港。吊具正在从井口提取标准货箱，基地刚结束一次维修。用货箱和检修车标定尺度。保留参考图的低机位，检查钢索、导轮和井口净空。用 1080p 输出可编辑 Blender 场景的验收静帧。

没有指定最终尺寸时，Skill 会提供 1080p 和 4K 两个选项，推荐 1080p。盲审预览仍用 720p 或 1080p。独立盲审需要支持独立审片的环境与用户授权。自检和独立审查分开记录。

| 要解决的问题 | 可复用的方法 |
|---|---|
| 侧面完整，背面如何补齐 | [参考拆解表、两套概念提示词和五种场景](references/design.md) |
| 材质像塑料，远看像桌面模型 | [制造工艺、日光、反射与诊断表](references/lookdev.md) |
| 机构没有相交，画面却像撞在一起 | [用固定机位分辨几何净距和视觉重叠](references/navigator.md) |
| 长任务内存持续增长，退出后又重开 | [分批、监控、停机和断点续渲](references/rendering.md) |

## 单独使用渲染工具

在仓库根目录执行。需要 Python 3.10+、Blender Cycles 和本地可写的输出目录。脚本仅用 Python 标准库和 Blender 自带的 bpy。已在 macOS 上使用 Blender 5.2.2 与 Metal 做实际渲染测试。Linux 的内存指标读取有离线测试，尚未实机验证。Windows 暂不支持。

```bash
python3 scripts/render_guard.py "/path/to/scene.blend" \
  --frames 1,30,72 --output "./renders/R1" \
  --resolution 1080p --samples 24
```

| 默认设置 | 行为 |
|---|---|
| 40 GiB | 单个受管 Blender 进程的停机阈值，可通过 `--limit-gib 24` 调低 |
| 0.25 秒 | 采样进程内存与系统压力的间隔。短时峰值可能超过阈值 |
| 4 帧 | 每批最多四帧，关闭持久数据，退出进程后再启动下一批 |
| 600 秒 | 日志无增长时停止。可用 `--timeout` 调整 |
| 原生 1080p | 用 `--resolution 4k` 明确选择 4K，换用独立目录 |

**暂停**　在输出目录创建名为 `PAUSE` 的空文件，当前批次结束后停止。Ctrl+C 可中止当前批次。

**恢复**　移走 `PAUSE`，再运行相同命令。只补缺失或损坏的帧。切换场景、采样、分辨率或外链资产版本时请换目录。超限、压力告警或工作进程崩溃后不自动重试。

**边界**　监控仅在通过启动器运行时生效。它不控制 Blender 界面、其他应用或独立显存。macOS 采样进程物理占用，Linux 读取 RSS 和交换空间。只运行可信的工程，先烘焙跨帧模拟。运行前可查看 [输出约束和完整参数](references/rendering.md)。

## 验证

```bash
python3 -B -m unittest discover -s tests -v
python3 scripts/render_guard.py --help
```

测试使用临时目录、模拟压力和小型 PNG 数据，无需真实占满内存。原项目的影像、场景文件与运行日志不随仓库分发。

## License

[MIT](LICENSE) © 2026 mactive
