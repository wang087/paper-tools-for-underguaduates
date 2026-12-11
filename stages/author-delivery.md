# 阶段 P/I：PPT 与收尾

> 本文件由主 `SKILL.md` 拆分而来（按链分组，懒加载）。
> **红线与全局契约遵守主 `SKILL.md`**（硬性要求 1–9、§5.1 分层获取、§5.2 鼠标政策、
> 闸门/数据契约），本文件不复制。进入本阶段才读本文件。

### 阶段 P：PPT 生成（可选，整合 ppt-master）

> **闸门**：`uv run python scripts/prepare_stage.py --check P`
> （退出码 3 = 准备阶段 `make_ppt=no`，本阶段跳过）
>
> **执行手册**：`ppt-integration/SKILL.md`（**必读**，含 Stage 1 / Stage 2 两步确认与确认后质量门）

**材料来源**：优先使用《`<作者名>_论文解读.md`》与阶段 H2 的《`<作者名>_研究方向综述.md`》；至少一类结构化解读材料非空。缺少 H2 时不得虚构综述网络内容，按 `ppt-integration/SKILL.md` 省略相应页面或停止该素材分支。

**确认与产物顺序（不可倒置）**：

1. 阶段 0 的 `make_ppt` **只决定是否进入阶段 P**；不在阶段 0 确认页数、画布、模板/自由设计或任何视觉方案。
2. 进入阶段 P 后，先整理素材并初始化项目。`--pages` 只作为初始预算建议，不是已确认页数，也不能替代后续选择。
3. 按 [`ppt-integration/SKILL.md`](../ppt-integration/SKILL.md) 完成 **Stage 1 → Stage 2** 两步确认：Stage 1 确认沟通契约与模板/自由设计；Stage 2 确认最终页数预算、画布及风格、配色、字体、图标、图片方案等。
4. 只有最终确认结果为 `stage: final` 且 `status: confirmed` 后，才由 Strategist 依据确认结果生成并校验 `design_spec.md` / `spec_lock.md`。不得以脚本默认值或硬编码风格替代用户选择；不得伪造确认回执。
5. Spec/Lock 通过校验后，主 agent **手写**每页 SVG；先做转义预检，再做 SVG 质检，最后按 ppt-master Step 7 串行导出。

```bash
# ① 准备材料与项目；页数仅为初始建议，最终页数由 Stage 2 确认
uv run python scripts/ppt_brief.py --pages=standard
# ② 完成 Stage 1 与 Stage 2 确认，确认前不得生成 design_spec.md / spec_lock.md
# ③ 确认后由 Strategist 生成/审计 Spec 与 Lock，再继续手写 SVG
# ④ 转义预检（裸 < / 裸 & 会破坏 XML）
uv run python scripts/ppt_brief.py --check-svg <project>/svg_output
# ⑤ svg_quality_checker.py 必须 0 error
# ⑥ Step 7 三条命令串行导出：total_md_split → finalize_svg → svg_to_pptx
```


**自动接入阶段 K 的图谱与方向综述整理**

| 项                      | 做法                                                                                                                                                                                                                              |
| ----------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 图谱                    | 从`.work_cdp/graph/*.png` 收集，**复制进 `<project>/images/`**，写入 `design_spec.md §VIII`（`Acquire Via: user`、`Status: Existing`，故 Step 5 不会去"获取"它们、不触发任何抓取），并在 §IX 生成整幅铺放的页面 |
| 为什么用 PNG 而不是 SVG | PPTX 的`<image>` 内嵌对 SVG 的支持随 PowerPoint 版本而异，栅格图最稳。阶段 K 默认只出 SVG，所以 `ppt_brief.py` **检测不到 PNG 时明确提示补跑 `--also-png`**，而不是悄悄少放一张图                                     |
| 方向综述整理            | 新增「三、方向综述整理」材料节与对应页面：每个方向 → 最紧密综述 + 已确认结论 + 未解决问题。数据源与《研究方向综述》**同源**，保证口径一致                                                                                  |
| 关闭                    | `--no-graphs` 可整体不接入                                                                                                                                                                                                      |

**产出**：PPT 项目落在流程输出根（默认 `PAPER_WORKDIR`，不落入 `vendor/ppt-master/projects/`）：
`<PAPER_WORKDIR>/<项目名>_<画布>_<日期>/exports/<项目名>_<时间戳>.pptx`
＋同项目下 `validation/*.report.json`。

---

### 阶段 I：收尾

- 校验 `<作者名>_paper_Exports/` 下 PDF 完整性（`store.validate_pdf`）与**页数合理性**
  （正文一般 ≥6 页；2 页件须排查是否为补充材料/图注页）。
- 用 `uv run --with pypdf python scripts/inventory_build.py` 生成 `全文清单.md`
  （哪些拿到全文、来源途径、页数、哪些只有摘要、原因）。
  > **「拿到全文」= PDF ∪ 网页正文**：第一层 EPMC fullTextXML、第二层-B 仓库副本
  > 只产正文不产 PDF，只数 PDF 会把已到手全文的篇目报成「未获取」。
  > 题录覆盖面 = `crossref_all.json` ∪ `.work_cdp/reviews/reviews.json`
  > （**入门链路没有 Crossref 总表**，只认前者会漏报）。
  > 题录总表优先读 `crossref_all.json`，回退历史名 `master.json`；
  > 阶段分组来自 `.work_cdp/periods.json`（**未配置就不分组**，不内置任何作者履历）。
  >
- 用 `rename_to_title.py` 确认全部 PDF 已按**题名**命名且索引已登记。
- 生成 `<日期根>/交付物索引.md`：`uv run python scripts/make_delivery_index.py`
  （**作者链路模式下由脚本产出**：产物清单 + 数据核验 + 限制申报）。
  交付总览、数据核验链、复现步骤与本次改造台账由主 agent 按需补充。
  > 索引**按链路分模式**：为什么必须分 —— 只认入门链路布局时，作者链路会得到
  > 一份「全部行写未产出、却仍 exit 0」的答非所问交付物。现在两条链路的产物同处**一个日期根**
  > （入门 `outputs/…`、作者 `<作者名>/…`），索引写在该日期根下，一份覆盖两条链路；
  > 只跑了一条就只出那一条；两条都没产物则 `exit 2` 并说明该跑什么。

**可选交付：联系导师邮件（`contact_email≠off`）**

> 执行手册：`email-integration/SKILL.md`（**必读**：五步 + 强制批判性审阅 + 质量门）

- 读 `.work_cdp/prepare_plan.json` 的 `contact_email`：`off` / 缺键 → 跳过，
  并在交付说明里写「阶段 0 未确认」；**不要为补邮件重写计划**。
- 硬前置：`<作者名>_论文解读.md`。缺则**不起草** —— 不得拿官网方向凑一封空话邮件。
- 产物：`<作者名>_联系导师邮件.md`（中文/英文正文 + 逐条依据 + 批判性审阅记录 +
  待补清单 + 发送前检查）。
- **零网络、零新脚本**；导师邮箱/职称以官网或阶段 S 名单为准，**不猜**；
  学生课程/项目/技能只由用户提供，agent 不得编造。
- 若 `make_delivery_index.py` 的索引未收录本文件，主 agent 在补充段加一行，
  注明 `contact_email` 取值。
- `report_artifacts` 申报交付物。
