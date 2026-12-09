# tmux 基础配置迁移

`tmux/base.conf` 保存原 `agent-dev` 的鼠标、剪贴板、边框、编号和 pane 编号显示时长设置。
`tmux/tmux.conf` 是加载基础配置及可用通知配置的入口。

默认安装仅自动接管已知的 `agent-dev/tmux/tmux.conf` 链接，或继续管理已经安装的 preset。
其他普通用户配置不会自动启用 preset；显式选择时才添加配置片段：

```sh
python3 tmux_tree.py install --component tmux --dry-run
python3 tmux_tree.py install --component tmux
python3 tmux_tree.py reload
```

- 标准旧配置改为链接到主项目入口，不修改旧仓库。
- 有自定义内容的旧配置会原样复制成本地 `.tmux.conf`，解除对旧仓库的依赖。
- 普通配置显式启用时，在顶部插入受管理的 source 块；后面的用户设置继续具有优先级。
- 未知自定义符号链接不会被覆盖；后来修改的配置或 preset 资源也会保留。

安装更改持久化配置；`reload` 会重载通知后再加载完整 `.tmux.conf`，保留用户覆盖的顺序。
通知 source 块和 preset 共用同一文件时，规划器按待写入状态处理，卸载也不会沿旧链接写回仓库。
归属记录为 `~/.local/state/iterm2-tmux-tree/tmux-preset-install.json`。

```sh
python3 -m unittest discover -s tests -p 'test_tmux_preset.py' -v
```
