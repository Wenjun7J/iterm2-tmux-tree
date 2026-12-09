# agy 底部状态栏

这里保留从 `agent-dev` 当前工作区迁入的 `token_statusline.py`，包括模型切换分段计价、
上下文、权限显示、5h/7d 配额和重置时间、token、子 agent 与后台监控的费用估算。
费用是估算值，不是账单金额。权限只读取并标注来源，不修改审批或沙箱策略。

统一安装默认包含 `agy-footer`，也可以独立操作：

```sh
python3 tmux_tree.py install --component agy-footer --profile /path/to/agy-profile
```

安装器管理 `statusLine.command/type/enabled`，保留 `padding`、`stack_with_default`
以及模型、权限、通知和标题等其他配置。旧的 `~/.config/agy` 目录链接会转到这里，
缓存的 `token_statusline.py`、`token_statusline.p`、`terminal_title.py` 命令继续可用。
未知自定义目录不会被覆盖；没有有效 profile 时也不会接管无关目录。

字段归属记录在 `~/.local/state/iterm2-tmux-tree/agy-footer-install.json`。
部分卸载只处理指定 profile，其余 profile 仍使用的共享链接会保留。
运行脚本仍接收 agy 的 JSON stdin，`--settings` 指定当前账号配置，避免跨账号猜测。

```sh
python3 -m unittest discover -s tests -p 'test_agy_statusline.py' -v
python3 -m unittest discover -s tests -p 'test_agy_footer.py' -v
```
