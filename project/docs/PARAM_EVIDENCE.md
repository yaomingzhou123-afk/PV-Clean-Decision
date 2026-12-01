# 关键参数实证与标定说明（PARAM_EVIDENCE）

> 本节用于向评委与现场运维人员**如实说明**本系统关键参数的来源与实证状态。
> 原则：**模型负责分析解释，确定性程序负责事实与安全；未经本站实测的参数一律标注为"未实证"，绝不把估算当实测。**

## 一、当前实证状态（诚实声明）
- 系统当前运行于**演示/试点前阶段**：关键参数的来源为 **用户输入 / 公开政策 / 文献经验模型 / 模型假设** 四类，
  **尚未接入任一真实电站的实测/合同数据**，因此参数台账中：
  - `verified = false`
  - `empirical_verified = false`
  - `verification_status = unverified_reference`
- 这**不是缺陷隐瞒**，而是系统主动把"未实证"暴露在参数台账（`metrics.provenance.params`）中，供评审与现场核对。

## 二、关键参数清单与来源类型
（当前取值以 `project/backend/data/pv_config.json` 为准；下表说明来源类别、适用条件与不确定度）

| 参数 | 含义 | 来源类型 | 来源引用（需按项目替换为真实依据） | 适用条件 | 不确定度 | 站级实证 |
|---|---|---|---|---|---|---|
| price_per_kwh | 上网/结算电价 | policy_reference | 项目所在地燃煤基准价/上网电价政策文件 | 省级电价政策 | 未本地核定 | 否 |
| cleaning_cost / labor_cost / water_cost / equipment_cost | 清洗成本（分项） | model_assumption | 清洗服务合同/报价（人工·水·设备） | 按地区与规模 | 未本地核定 | 否 |
| base_rate_per_day / pm10_factor / pm25_factor / pm25_ref / max_loss / tilt_factor | 积灰-污损经验模型系数 | literature_model | 公开积灰/污损研究经验区间（需按文献核对并本地标定） | 多尘大陆性气候 | 文献区间，未本地标定 | 否 |
| recovery_efficiency / rain_clean_effect / rain_clean_threshold_mm | 清洗恢复与自然清洁 | literature_model | 公开清洗恢复/降雨清洁研究 | 常规清洗工艺 | 未本地标定 | 否 |
| efficiency / pvgis_loss_pct | 系统效率 / 系统损失 | model_assumption / public_dataset | 光伏设计常用损失与 PR 假设（PVGIS 等公开资料） | 通用晶硅系统 | 待按现场 PR 校准 | 否 |
| downtime_hours | 清洗停机时长 | model_assumption | 运维记录（需替换） | 常规作业 | 未评估 | 否 |
| wind_limit_ms / rain_limit_mm / min_clean_interval_days | 安全与间隔阈值 | user_policy | 用户配置的作业规程（非行业统一标准） | 按现场规程 | 策略值 | 否 |
| capacity_mw / lat / lng / days_since_clean | 站点参数 | user_input | 电站铭牌/并网容量、坐标、运维记录 | 站点 | 以实际为准 | 否 |
| horizon_days / low_soiling_threshold_pct / partial_min_ratio / partial_max_ratio | 评估期与策略假设 | model_assumption | 策略设定（启发式） | 通用/分区清洗 | 未本地标定 | 否 |

> 说明：以上"来源引用"是**类别与检索方向**，不是伪造的具体文号/链接。正式试点时必须以电站合同、电价文件、运维台账、实测序列替换。

## 三、如何把"未实证"升级为"已实证"（试点落地清单）
对每个关键参数，提供以下证据之一并登记，即可将 `empirical_verified` 置为 true、`verified` 置为 true：
1. **电价**：电站结算电费单 / 购售电合同 → 覆盖 `price_per_kwh`。
2. **清洗成本**：清洗服务合同或运维报价（人工/水/设备分项）→ 覆盖 `labor_cost/water_cost/equipment_cost`。
3. **污损与恢复**：真实电站"清洗前后发电量 / PR / 积灰实测"序列 → 标定 `base_rate_per_day/pm10_factor/max_loss/recovery_efficiency/rain_clean_effect`，并给出拟合误差。
4. **系统效率**：逆变器/电表历史发电 vs 理论发电 → 标定 `efficiency`、校准 `pvgis_loss_pct`。
5. **停机时长**：运维工单记录 → `downtime_hours`。
6. **安全/间隔阈值**：现场作业规程/设备厂家要求 → `wind_limit_ms/rain_limit_mm/min_clean_interval_days`。

登记字段（参数台账中已内置）：
```
source_type        来源类型（user_input/policy_reference/literature_model/public_dataset/model_assumption）
source_ref         来源引用（合同编号/文号/数据集名/文献）
applicability      适用条件（地区/气候/工艺/规模）
uncertainty        不确定度/误差范围或"未评估"
verified           是否已核实（真实、可核验、经过验证）
empirical_verified 是否经本站实测
```

## 四、验证与误差（试点时应补充）
- 标定后需给出**误差评估**（如污损率拟合 MAE、净收益相对误差），并说明**适用范围与边界**。
- 未完成上述前，系统对"清洁/暂缓"的结论应视为**模型建议**，最终以现场检测与运维判断为准。

## 五、与可信 AI 的关系（答辩口径）
- 本系统不隐藏不确定性：参数台账把"来源类型/不确定度/是否实测"全部暴露，决策附证据链与 `trace_id`。
- 这正是"AI 只解释、程序管事实与安全"的体现：**参数没实证，就不声称是实测结论**。