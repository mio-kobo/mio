# `bunko/kiso/aot/haruka/` — 只读规则表消费端（默认关闭）

本目录是 Haruka Phase 2 的零依赖、默认关闭（opt-in）规则表加载与匹配 stub，**未**接入默认 `mio build`、`bootstrap/` seed 或 6 平台构建链路。

- 仅依赖 `kiso/{array,encoding/json,fs}`，不包含任何 Metal / Swift / Z3 依赖。
- 规则格式与 `selfhost/haruka/cache.mio` 的版本 1 紧凑 JSON 数组严格一致。
- 调用端通过 `load_rules_opt_in(path, cpu_profile, enabled)` 显式开启；当 `enabled == iie` 或 `path == ""` 时直接返回关闭态空表（零 I/O）。
- `match_rule(table, task_key)` 仅在同时满足以下条件时返回规则：
  1. `table.enabled == hai`
  2. `rule.cpu_profile == table.cpu_profile`
  3. `rule.z3_proven == hai`
  4. `rule.speedup_milli >= 1030`（即相对基线实测加速 `>= 1.030x`）
