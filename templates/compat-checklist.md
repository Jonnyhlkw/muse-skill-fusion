# 兼容性检查清单（合并升级 v2，第 4–5 步）

借 Pact 消费方契约思想：接口是给消费方的承诺，改接口先问消费方。自研实现 = merge_gate.py contract/symbols（stdlib AST 快照差分）。

## 合并前
- [ ] 对被改目录存接口基线：`merge_gate.py contract <现行目录> <现行目录>` 验脚本可跑；基线快照随 staging 保存（before/ 副本或 git 引用）。
- [ ] 列消费方：`merge_gate.py impact <仓库> <变更文件>` 输出受影响文件；跨仓消费方（cron、其他技能、MCP 注册）人工补列。

## 合并后（staging 内）
- [ ] `merge_gate.py symbols <before> <after>`：无未豁免移除（防锚点吞块/误删）；有意移除的符号逐个写 --allow-removed 并在报告注明理由。
- [ ] `merge_gate.py contract <before> <after> --callers <消费方目录>`：硬破坏（删函数/删参数/新增必填参数/删 CLI 旗标）= 拦截。处置二选一：改适配层保兼容，或书面豁免（写明受影响调用方、迁移方式、维护者知情）。
- [ ] 配置格式变化：新旧配置各跑一遍加载冒烟；升级会覆盖配置的件（如 npm install 覆盖 settings）先备份配置、升级后恢复并 diff。
- [ ] 新行为开关门控：新路径默认关（env/配置开关），观测窗内可一键关回旧路径；开关本身进契约快照。

## 分级
- 硬破坏未处置 → 不许 keep（拦截）。
- 兼容变化（加参数带默认值、加新函数）→ 记录放行。
- 仅警告项（签名变化但兼容）→ 报告留痕，不拦。
