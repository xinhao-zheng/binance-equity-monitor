# binance-equity-monitor

A read-only portfolio monitor for a Binance master account and its sub-accounts. It tracks net asset value (NAV) for each account and the portfolio.
面向币安母子账户的只读组合监控工具。母账户、各子账户与组合分别核算净值。

---

## Layout | 目录

```text
.
├── core/             # valuation, history and reports · 估值、历史与报表
├── main.py           # check, once, run · 自检、单次采样与常驻运行
├── config.toml       # schedule, accounts and credentials · 调度、账户与凭据
├── startup.json      # PM2 process definition · PM2 进程配置
├── requirements.txt  # Matplotlib, NumPy, Pillow
├── README.md         # deployment and operation · 部署与运行
└── LICENSE           # MITNC-1.0
```

---

## Install | 部署

**Windows PowerShell** · Replace `SERVER_IP` and run from the project root. If the target directory exists, the script skips the upload.
替换 `SERVER_IP`，在项目根目录执行。目标目录已存在时不上传。

```powershell
$server = 'ubuntu@SERVER_IP'
ssh $server 'mkdir -m 700 /home/ubuntu/binance-equity-monitor'
if ($LASTEXITCODE -eq 0) {
    scp -r core main.py config.toml requirements.txt startup.json "${server}:/home/ubuntu/binance-equity-monitor/"
    if ($LASTEXITCODE -eq 0) { ssh $server }
}
```

**Ubuntu 24.04 LTS · Python 3.12** · Run the remaining commands on the server as `ubuntu`.
以下命令均在服务器上以 `ubuntu` 用户执行。

```bash
cd /home/ubuntu/binance-equity-monitor &&
chmod 600 config.toml &&
sudo apt-get update &&
sudo apt-get install -y python3-venv ca-certificates fonts-noto-cjk nano nodejs npm &&
sudo npm install -g pm2 &&
/usr/bin/python3 -m venv .venv &&
.venv/bin/python -m pip install -r requirements.txt &&
.venv/bin/python -m pip check
```

---

## Configuration | 配置

```bash
nano config.toml
```

Set the Binance master account’s read-only API key and secret under `[credentials]`. Add the full WeCom bot webhook URL. Restrict the key to the server’s outbound IP. Keep credentials out of Git.
在 `[credentials]` 填写币安母账户的只读 API Key、Secret 和企业微信群机器人的完整 Webhook 地址。在币安将服务器出口 IP 加入密钥白名单。勿将凭据提交到 Git。

With the [default settings](config.toml), the monitor samples every five minutes and reports at ten minutes past each hour (UTC+8).
按[默认配置](config.toml)，每 5 分钟采样，每小时第 10 分钟报送（UTC+8）。

`portfolio_accounts` selects the entire portfolio by alias. Use `[]` for all available accounts or list each member, including `Master` if needed. Leave `[accounts]` empty for automatic sub-account aliases.
`portfolio_accounts` 按别名确定统计范围。`[]` 计入全部可用账户，指定名单时仅计入所列账户，母账户填 `Master`。`[accounts]` 留空时自动生成子账户别名。

---

## Check | 自检

```bash
.venv/bin/python main.py check
```

`check` reads live Binance data and renders charts in memory. It validates the webhook format without sending a message or saving a snapshot.
`check` 读取币安实时数据，在内存中制图，不写入快照。仅校验 Webhook 格式，不推送。

| Output · 输出 | Expected · 预期 |
|---|---|
| `master` · `accounts` · `markets` | Check membership and market count. · 核对母账户是否计入、账户数与行情数 |
| Access · 访问 | `webhook=format-ok` · `positions=True` · `transfers=True` |
| `ALL` · `30D` · `7D` | Three nonzero image sizes in bytes · 三张图的字节数均大于零 |

---

## Run | 运行

After the checks pass, start a single instance of `main.py run` through PM2.
自检通过后，用 PM2 启动一个 `main.py run` 进程。

```bash
pm2 start startup.json &&
pm2 status &&
pm2 startup
```

Confirm `online` and run the full `sudo` command printed by `pm2 startup`. Then save the process list.
确认进程为 `online`，执行 `pm2 startup` 输出的整条 `sudo` 命令，再保存进程列表。

```bash
pm2 save &&
pm2 logs binance-equity-monitor --lines 30 --nostream
```

Check the log for `snapshot` after sampling and `complete` after delivery. Verify `ALL`, `30D`, `7D` and the optional equity summary in WeCom.
采样后查 `snapshot`，报送后查 `complete`。首期在企业微信群核对 `ALL`、`30D`、`7D` 三张图及可选的权益摘要。

| Command · 命令 | Effect · 作用 |
|---|---|
| `pm2 restart binance-equity-monitor` | Reload the configuration. · 重启并读取新配置。 |
| `pm2 stop binance-equity-monitor` | Pause sampling and delivery. · 暂停采样与报送。 |
| `.venv/bin/python main.py once` | Write one snapshot and three local charts without sending. · 记录一次快照，保存三张图，不推送。 |

Only the latest batch can resume, within one hour of its scheduled time. For `uncertain` or `failed`, check WeCom and the log. The monitor never resends a message if the receipt is unknown.
仅在报送时点后一小时内续发最新一批的未发项。遇 `uncertain` 或 `failed`，核对群消息和日志。回执不明的消息不重发。

---

## Accounting | 核算

**Equity** · Sum spot, net cross margin and futures margin balances including unrealized P&L. A Portfolio Margin master uses actual equity in place of cross margin and futures (1 USD ≈ 1 USDT). Funding, Earn and isolated margin accounts are excluded.
**权益** · 汇总现货、全仓杠杆净资产和合约保证金余额，含未实现盈亏。母账户启用统一账户时，以实际权益替代全仓杠杆及合约余额（1 USD ≈ 1 USDT）。不含资金钱包、理财和逐仓杠杆账户。

**Cash flows** · Internal transfers cancel. Confirmed flows across the portfolio boundary adjust units. Fees remain costs. Missing records can affect returns.
**资金流** · 组合内划转相抵。跨范围划转、现货充值和母账户提现按确认流水调整份额，手续费计入成本。未识别的资金流可能影响收益率。

**Review** · After adjusting for known transfers, the monitor rechecks any change of 30% or more in account or portfolio equity. It stores unverified readings and plots only confirmed values.
**复核** · 扣除已知划转后，组合或子账户权益涨跌达 30% 时复核。确认的涨跌照实记录，待核读数留存，不计入曲线。

**History** · Keep `config.toml` and `data/equity.sqlite3` on upgrade. After a restart, additions enter at their first confirmed equity and exits leave at their last. Earlier returns stand. Positions are stored by account. Unrecoverable exposures stay blank.
**历史** · 升级保留 `config.toml` 和 `data/equity.sqlite3`。修改名单并重启后，按加入时首笔、退出前末笔确认权益调整份额，保留以往收益。持仓按账户保存，无法还原的历史敞口留空。

| Status · 状态 | Meaning · 含义 |
|---|---|
| `partial` | NAV restarts where the latest gap in transfer records ends. · 从最近一次划转记录缺口的终点重算净值。 |
| `raw` · `unadjusted` | Equity changes without transfer adjustments, for a sub-account and the portfolio respectively. · 子账户与组合分别按原始权益计算变化。 |

---

## Encoding | 编码

UTF-8, no BOM, LF line endings. · UTF-8，无 BOM，LF 换行。

---

## License | 许可

[MITNC-1.0](LICENSE)

Fonts · 字体　[Inter](core/fonts/inter-OFL.txt) · [JetBrains Mono](core/fonts/jetbrainsmono-OFL.txt) · SIL OFL 1.1
