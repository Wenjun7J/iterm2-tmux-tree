# Codex 显示与输入配置

`tui.toml` 只管理三个已迁移字段：`status_line`、`status_line_use_colors` 和
`disable_paste_burst`。标题与通知分别由已有组件管理，模型和权限策略不在模板范围内。

统一安装默认包含 `codex-display`，也可以独立操作：

```sh
python3 tmux_tree.py install --component codex-display --profile /path/to/codex-home
```

`disable_paste_burst` 保留原有 iTerm2 Cockpit 发送兼容设置：避免正文和末尾 Return
一次写入时被当成同一段待确认的粘贴。已运行的 Codex 在重新启动／恢复会话后读取配置。

每个 profile 的 `.iterm2-tmux-tree-codex-display.json` 保存逐字段原值和安装值。
已有匹配配置只建立归属记录，不重排 TOML；卸载保留用户后续修改，其他账号和其他字段不变。

```sh
python3 -m unittest discover -s tests -p 'test_codex_display.py' -v
```
