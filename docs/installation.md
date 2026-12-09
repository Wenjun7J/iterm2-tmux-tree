# 统一安装与配置管理

`tmux_tree.py` 是 `iterm2-tmux-tree` 的统一管理入口，要求 Python 3.11+。
它统一管理 agy/Codex 标题、底部状态栏、Codex 输入兼容配置、通知与清理任务，
以及 iTerm2 AutoLaunch 入口和四项偏好设置。原 `agent-dev` 的 tmux 基础配置
也已迁入；普通用户的自定义 tmux 配置只在显式选择 preset 时启用。

## 常用命令

在项目根目录执行：

```bash
python3 tmux_tree.py profiles             # 列出受管理的 profile 和安装情况
python3 tmux_tree.py check                # 检查配置差异，不写文件
python3 tmux_tree.py install --dry-run    # 预览完整安装计划
python3 tmux_tree.py install              # 保存检查点，统一安装
python3 tmux_tree.py reload               # 重载通知 hooks 和清理任务
python3 tmux_tree.py restart              # 调用现有 restart.sh 重载侧边栏
python3 tmux_tree.py uninstall --dry-run  # 预览卸载
python3 tmux_tree.py uninstall            # 按归属记录恢复设置
```

`install.sh`、`uninstall.sh` 现在仅转发到统一入口，支持同样的选项。
原有 `agy_title.py`、`codex_title.py` 和 `notification_setup.py` 的安装命令
也转发到统一入口；原路径继续可用。

`check` 的退出码：`0` 表示已是最新，`1` 表示有差异，`2` 表示配置无效或执行失败。
检查和 dry-run 只读取文件与偏好设置，不创建备份、写配置、调用 tmux 重载或修改 launchd。
输出只列路径、偏好键和操作类型，不打印账号配置内容。

## Profile 管理

根目录的 `profiles.json` 是统一的 profile 清单：

```json
{
  "codex": [".codex", ".codex-account2", ".codex-account3", ".codex4"],
  "agy": [".gemini/antigravity-cli", ".gemini/antigravity-cli2", ".gemini/antigravity-cli3"]
}
```

条目是 profile 目录，支持相对于 `--home` 的路径或绝对路径。不展开通配符；
不存在的 profile 会显示提示并跳过，不创建账号配置。显式清单限定安装范围；
缺省清单首次迁移时可接管已有归属记录的旧 profile，并提示未被纳入清单的新账号。
使用 `--profiles /path/to/profiles.json` 可换用自己的清单。
显式指定的清单必须存在；路径拼错会直接报错，不会退回自动发现并扩大修改范围。
卸载会合并历史受管理 profile 列表，避免清单移除条目后遗留本项目的设置。

只操作一个组件或一个自定义账号：

```bash
python3 tmux_tree.py install --component codex --profile /path/to/codex-home
python3 tmux_tree.py check --component agy
```

| 组件 | 管理内容 |
| --- | --- |
| `agy` / `codex` | 原有标题接入，仍保持 title-only 行为 |
| `agy-footer` | agy 底部状态栏、账号绑定及旧目录兼容入口 |
| `codex-display` | Codex 底部状态栏、颜色及 Cockpit 输入兼容设置 |
| `notifications` | 完成回调、BEL、桌面通知及清理任务 |
| `iterm` | AutoLaunch 和 iTerm2 偏好设置（macOS） |
| `tmux` | 可选的鼠标、剪贴板、边框和编号 preset |

默认启用标题、footer/display、通知及平台适用的 iTerm2 配置；`tmux` 只在发现已知旧链接或已安装 preset 时自动接管，
也可以用 `--component tmux` 显式启用。可以重复使用 `--component`。
`--profile` 适用于单个标题或 footer/display 组件。
同一账号的标题和 footer 分别记录归属，卸载其中一个不会丢失另一个的历史 profile 信息。
自定义第三方 Codex `notify` 回调继续保留，通知安装不会覆盖它。

## 完整计划与回滚

各组件先生成纯读取计划，再一次性执行。后一个组件会读取前一个组件尚未落盘的结果，
因此同一个 `config.toml` 内的标题与通知修改会合并为一次写入。
所有配置解析、路径和冲突检查都在写入前完成。
安装、回滚和恢复还会校验物理父目录路由；目录在操作中被移动或重定向时会停止写入，
保留冲突检查点，避免沿新符号链接修改其他位置。

每次实际变更生成一个私有检查点：

```text
~/.local/state/iterm2-tmux-tree/backups/<时间戳>-<随机后缀>/manifest.json
```

检查点仅记录本次操作改动字段的逆向增量、符号链接/原有权限、SHA-256 指纹与 iTerm2 偏好值，
不将未改动的账号配置或凭据全文复制到磁盘。
中途写入或偏好更新失败时，已完成的组件一并回滚。运行时重载失败时，
回滚配置后还会尝试恢复先前的 hooks/清理任务；若回滚遇到冲突，会保留检查点并返回错误。
没有配置差异时不创建新备份。

备份目录权限为 `0700`，检查点文件为 `0600`，且必须留在仓库外；管理器拒绝把安装状态、
备份写入本项目目录。已完成的检查点自动保留最近 10 份并清理更旧目录（存在回滚冲突的检查点
会一直保留直至处理）。
原有标题备份和 `notifications-install.json` 仍作为字段归属记录使用，升级会继续接管它们。

## 恢复与卸载的区别

恢复某次统一管理操作：

```bash
python3 tmux_tree.py restore ~/.local/state/iterm2-tmux-tree/backups/<检查点目录>
```

- **restore** 恢复该操作前的完整文件和偏好值。它先校验全部目标和备份内容；
  若操作后文件或偏好有变化，则在任何写入前停止。成功恢复还会生成一个可撤销此次恢复的检查点。
- **uninstall** 依据字段归属撤销本项目的设置，保留后来修改的其他账号配置和用户自定义项。

旧 `agent-dev` 的历史备份由同一 `restore` 命令识别，详情见
[历史检查点兼容](legacy-backups.md)。旧原件不会被修改或消耗；恢复前会检查全部目标和备份，
并生成可撤销恢复的反向检查点。旧目录备份可能包含完整账号配置，保存在私有
`legacy-restores` 目录，不参与新 delta 检查点的自动清理。

本次配套更新的 `agent-dev`（提交 `3241f9a`）将旧 `agent_dev.py` 和通知入口退役为转发，不再独立写配置。
保留兼容入口可以让缓存了旧命令的 agent、历史通知继续工作；后续开发和安装以主项目为准。
另一份尚未更新的旧仓库仍可能独立写配置，不应再用它安装。

## 隔离与运行时

```bash
python3 tmux_tree.py install --home /temporary/home --state-dir /private/state --dry-run
python3 tmux_tree.py install --skip-runtime
```

真实 home 下默认使用 `XDG_STATE_HOME/iterm2-tmux-tree`，未设置时使用上面的 `.local/state` 路径。
自定义 home 默认将状态放在该 home 下，且不会访问本机 iTerm2 偏好或重载实际 tmux/launchd。
`--state-dir` 可指定状态和检查点目录；后续操作应继续使用同一目录，旧状态不会自动搬迁。

`--skip-runtime` 跳过 tmux/launchd 激活，不影响计划中的持久化配置写入。
在真实 macOS home 上，安装成功后会重载通知 hooks 和清理任务；不会切换窗口或向终端输入命令。
基础 preset 的运行时设置通过 `reload` 加载完整 `.tmux.conf`，保留用户覆盖的顺序。
侧边栏代码更新使用 `restart`；新启动的 agent 会读取更新后的 profile 配置。
卸载后仍需在 iTerm2 Scripts → Manage 停止 Tree 脚本，才能卸载运行中的侧边栏。

## 验证

```bash
python3 -m unittest discover -s tests -v
```

安装测试使用临时 home 和模拟偏好后端，覆盖计划无写入、跨组件修改合并、
中途失败回滚、恢复冲突、损坏备份、符号链接更换、profile 清单和重复安装/卸载。
不向用户正在使用的 tmux 会话发送测试通知或导航操作。

组件细节：[agy footer](../agy/README.md)、[Codex display](../codex/README.md)、
[tmux preset](tmux-preset.md)。
