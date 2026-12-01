# 国内数据源部署说明（华为云 / 校园网，无需翻墙）

> 适用场景：学校网络禁止访问国外站点，或部署在**华为云大陆区**（Open-Meteo / PVGIS 可能连接超时）。
> 系统支持通过环境变量切换为**国内和风天气（QWeather）**，业务公式、七 Agent、决策逻辑均不变。

## 一、为什么需要切换
| 数据 | 默认源 | 大陆可用性 |
|---|---|---|
| 天气预报（降水/风速/云量/温度） | Open-Meteo | 可能超时 |
| 空气质量（PM10/PM2.5） | Open-Meteo Air | 可能超时 |
| 历史辐照 E_d | PVGIS | 可能超时，且国内无免费逐点替代 |

切换后：天气+空气走和风（国内直连）；PVGIS 默认跳过，理论发电改用"预报辐照降级公式"。

## 二、配置（仅改 .env，不改代码）
在 `project/.env`（由 `.env.example` 复制）中设置：
```
WEATHER_PROVIDER=qweather
QWEATHER_API_KEY=你的和风天气Key      # 只写本机/服务器 .env，已被 .gitignore 排除，切勿提交
QWEATHER_HOST=https://devapi.qweather.com
# 如确实可访问 PVGIS，可开启；否则默认 0 跳过国外源
ENABLE_PVGIS=0
```
重启后端即可：`cd backend && python -m uvicorn main:app --host 0.0.0.0 --port 8001`

> 不配置 `QWEATHER_API_KEY` 时，qweather 模式会**降级为内置样例**并在页面上标注"数据不足/模拟"，不会伪装真实数据。

## 三、字段映射与单位（实现见 `data_sources/qweather_source.py`）
- 预报：`/v7/weather/3d`
  - `precip` → 降雨 mm；`windSpeedDay`（km/h）→ **÷3.6 转 m/s**；`cloud` → 云量 %；`tempMax/min` → 温度。
  - 日辐照：和风免费版**不提供**，使用"晴空+云量"确定性估算（`irradiance_estimated=true`，**明确标注估算，非实测**）。
- 空气：`/v7/air/now`
  - `pm10`、`pm2p5` → 空气质量输入（近时实时代理，非地面站实测）。

> 诚实性：以上估算/代理均在数据记录与证据链中标注，不把估算当实测；如需"本站实测"，请以真实电站清洗前后发电/积灰数据标定。

## 四、历史辐照（E_d）的三种处理
1. **用户输入 E_d（推荐，符合"参数实证"）**：由电站提供的年等效/辐照 → 作为 `theoretical` 输入，理论发电直接用真实基准。
2. **预报辐照降级公式**：无 PVGIS 时按估算辐照 × 系统效率计算，页面对应标注"降级公式（估算）"。
3. 有预算可接国内商业气象/太阳能资源数据。

## 五、网络与合规
- 和风天气为国内服务，华为云大陆区可直连，延迟低；免费开发版有额度限制，正式演示建议关注配额。
- 数据源均带**超时/重试/降级**；失败自动回退内置样例并显式标注，不会中断页面。
- 长春等地区示例坐标可直接演示；正式使用按电站实际经纬度填写。

## 六、验证
- 单元测试：`tests/test_qweather_provider.py`（mock 响应，校验单位换算/字段映射/无 Key 报错/provider 切换/异常降级/**密钥脱敏**）。
- 全量回归：`python -m pytest tests -q`（应 **307 passed**）。
- 本沙箱可连通和风主机，但使用 devapi 主机返回 **403**（鉴权/主机不匹配），需按下方配置控制台 API Host。

## 七、常见问题：403 / 鉴权失败
和风新版要求使用**控制台里该项目的 “API Host”**（形如 `https://<你的项目>.re.qweatherapi.com`），而不是 `devapi.qweather.com`：
1. 登录和风控制台 → 项目管理 → 打开项目，复制 **API Host**；
2. 确认 Key 属于同一项目、已开通“天气预报 / 空气质量”权限、账号已实名；
3. 在 `.env` 设置 `QWEATHER_HOST=https://<你的API Host>` 后重启后端；
4. 仍 403：Key 与主机/项目不匹配或已失效 → 重新生成 Key。

> 安全：错误信息已做**密钥脱敏**（`key`/`token` 不会出现在日志、健康状态或前端证据链）。