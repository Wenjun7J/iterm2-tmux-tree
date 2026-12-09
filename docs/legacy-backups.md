# agent-dev 历史检查点恢复

统一入口可以识别旧 `agent-dev` 的 `version=1/status=installed` 检查点：

```sh
python3 tmux_tree.py restore /path/to/old-agent-dev-backup
```

恢复兼容器独立于旧仓库代码，支持文件、符号链接和原 `.config/agy` 目录（包括 Git 数据）。
所有目标及备份内容都先完整校验，随后才开始替换；任一目标有后续变化、备份损坏或缺失时，
整次恢复会在写入前停止。目标必须位于所选 home 内，跨 home 或重叠路径会被拒绝。
对于其他测试 home，使用 `--home /path/to/home --skip-runtime`。

旧检查点不会被修改或消耗。成功恢复会输出一个反向检查点，可以用同一个命令撤销此次恢复。
反向检查点放在 `~/.local/state/iterm2-tmux-tree/legacy-restores/`，沿用旧格式，可能保存完整账号配置
和目录数据：检查点目录为 `0700`，manifest 为 `0600`，不会进入仓库，也不参加新 delta 检查点的
最近 10 份清理。普通安装仍使用增量检查点。

已经由旧工具恢复并消耗原文件的检查点不能凭空重建。后续迁移若已改变目标，恢复更早检查点
也会按冲突拒绝；需先回退相关后续操作或选择与当前状态匹配的检查点。运行时重载失败时，
统一入口会尝试用反向检查点撤销恢复并重新加载先前配置。

```sh
python3 -m unittest discover -s tests -p 'test_legacy_backup.py' -v
```
