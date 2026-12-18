# OKX × Bitget 永续价差套利控制台

部署在服务器上，用浏览器访问。一个程序同时做四件事：

1. **采集行情**：OKX 和 Bitget 的公开盘口 + 资金费率，存到 `data/`
2. **实时模拟交易**：按策略规则实时开平仓，**不下真单、不需要 API Key**
3. **一键回测**：用已采集的数据挑出每个币的入场阈值，判断哪些币值得做
4. **网页展示**：从策略状态到收益结果都能看到，参数也能在网页上改

## 页面

| 页面 | 内容 |
|---|---|
| **总览** | 模拟交易收益表（24h 净收益、价差、手续费、资金费、循环、真实年化，和参考截图同样的口径）、累计收益曲线、最近平仓记录 |
| **实时价差** | 每个币两边的价差走势、入场阈值线、模拟持仓时段、盘口和资金费 |
| **回测** | 点按钮运行回测，结果直接显示在页面里 |
| **参数** | 手续费、入场阈值、延迟、仓位等，保存后立即生效 |
| **系统** | 交易所连接状态、消息速率、数据量、磁盘空间 |

## 先在本机预览（不联网也行）

```bash
pip install -r requirements.txt
python app.py --demo
```

打开 http://127.0.0.1:8080 。演示模式的行情是随机生成的，只用来看界面。

## 部署到服务器

服务器建议选 **东京或香港**（离两个交易所的撮合服务器近），1 核 2G 足够。以 Ubuntu 为例：

```bash
sudo apt update && sudo apt install -y python3-venv
cd ~ && git clone <你的仓库地址> perp-arb   # 或者用 scp 把文件夹传上去
cd perp-arb
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python selftest.py                 # 应该显示"全部通过"
```

先在前台试跑一次，确认两个交易所都能连上（日志里出现"已连接并订阅"）：

```bash
.venv/bin/python app.py
```

然后装成系统服务，开机自启、崩溃自动重启：

```bash
sudo cp deploy/perp-arb.service /etc/systemd/system/
sudo nano /etc/systemd/system/perp-arb.service
```

把里面的 `User`、路径和 `PERP_ARB_PASSWORD` 改成你自己的，然后：

```bash
sudo systemctl daemon-reload && sudo systemctl enable --now perp-arb
```

浏览器打开 `http://服务器IP:8080`，用户名随便填，密码是你设置的那个。记得在云服务商的安全组里放行 8080 端口。

### 关于安全

- 不设置 `PERP_ARB_PASSWORD` 时，程序只监听 127.0.0.1，外网访问不到。
- 密码是 HTTP 基本认证，**没有加密**。更稳妥的做法是不对外开放，用 SSH 隧道访问：

  ```bash
  ssh -L 8080:127.0.0.1:8080 ubuntu@服务器IP
  ```

  然后在自己电脑上打开 http://127.0.0.1:8080 。这时 service 文件里的 `--host 0.0.0.0` 可以去掉。

## 品种怎么选

默认是**自动选币**：启动时查询两个交易所，选出两边都有 USDT 永续、且两边 24h 成交额都不低于 300 万 USD 的币，按成交额取前 60 个。
这些都可以在网页的"参数 → 品种"里改（最低成交额、最多品种数、排除、必选），也可以切回手动列表。改完要重启程序：

```bash
sudo systemctl restart perp-arb
```

每天重启一次会按最新成交额重新选币。行情数据默认保留 30 天，更早的自动删除。

## 建议的使用流程

1. 部署后先让它跑 **3 天以上**，期间模拟交易用默认阈值（25 bps）
2. 在"回测"页点运行，看哪些币标"做"
3. 回测完成后，模拟交易自动改用回测挑出的阈值；"不做"的币停止模拟
4. 再看 1～2 周模拟交易的真实年化。模拟结果稳定后，才进入第二阶段（接 API Key 实盘下单）

## 文件

| 文件 | 作用 |
|---|---|
| `app.py` | 网页服务 + 启动行情和模拟交易 |
| `engine.py` | 实时价差计算、模拟交易、收益统计 |
| `collector.py` | 交易所 WebSocket 连接（也可以单独运行，只采集数据） |
| `analyze.py` / `report_html.py` | 回测和回测报告页 |
| `static/index.html` | 网页界面 |
| `config.json` | 所有参数（网页上改的也存在这里） |
| `deploy/perp-arb.service` | systemd 服务文件 |

## 已知简化

- 模拟成交假设每腿名义金额都能按一档价格成交，没有计入冲击成本
- 资金费按持仓跨过结算时间时的预测费率估算
- 程序重启时，未平仓的模拟仓位会丢失（已平仓的记录保存在 `data/paper_trades.csv`）
- 两个交易所之间的资金划转成本没有计入
