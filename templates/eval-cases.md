# 验收用例集模板（promptfoo）

把「验收三测」落成可复现的用例集：合并前写好用例，合并后跑同一套，
新版不严格更好就不算升级完成。本模板以 wash_qc 数字质检为例
（2026-12-09 本机实测 5 条用例 7/7 断言通过，见仓库 README 工具链表）。

## 结构

```text
eval/
  promptfooconfig.yaml   # 用例集：输入 + 期望裁决
  assert_<skill>.py      # 断言：调被测技能的真实逻辑核期望
```

## promptfooconfig.yaml 要点

- provider 用 `echo` 时，草稿原文透传给断言，断言里跑被测逻辑——
  适合「输入文本 → 裁决输出」型技能（质检、筛选、分类），零模型调用、结果确定。
- 每条用例：`vars` 放输入与期望关键裁决，`assert` 用 python 断言核期望子串/结构。
- 用例要覆盖：高风险命中、边界命中、干净样本零命中，至少各一条。

## 运行（遥测必须关）

```bash
PROMPTFOO_DISABLE_TELEMETRY=1 PROMPTFOO_DISABLE_UPDATE=1 \
  promptfoo eval -c promptfooconfig.yaml --no-cache
```

promptfoo 默认收集匿名使用遥测并查 npm 更新，两个环境变量关掉后
本地 eval 不出网（只连你配置的 provider）。

## 对比测怎么跑

1. 合并前跑一遍，存结果表（通过数/失败用例）。
2. 合并后跑同一套：通过数严格更多（或同通过数但耗时/成本更低）才算变强。
3. 变异演示：故意改坏一处逻辑重跑， harness 必须能抓到失败——
   抓不到的用例集等于没测（本机实测：删掉 qc_scan 的亿级 Token 规则后，
   对应用例当场变红）。
4. 结果表贴进合并记录的「实测证据」一节。

## 诚实边界

- echo+断言测的是技能逻辑本身，不测模型调用质量；模型型技能要换真实
  provider 再跑一遍，并标清模型与温度。
- 用例集覆盖不到的输入形态，验收结论不外推。
