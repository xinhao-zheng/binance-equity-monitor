# binance-equity-monitor

Read-only Binance sub-account monitoring. Hourly equity and exposure reports to WeCom.
仅读取币安子账户。每小时第 10 分钟（UTC+8）采集权益与敞口，向企业微信依次推送 `ALL`、`30D`、`7D` 和摘要。

---

## Layout | 目录

```text
.
├── core/             # collection, accounting and delivery · 采集、核算与推送
├── main.py           # entry point · 入口
├── config.toml       # schedule, accounts and credentials · 调度、账户与凭据
├── startup.json      # PM2
├── requirements.txt  # Matplotlib, NumPy, Pillow
├── README.md         # deployment and operation · 部署与运行
└── LICENSE           # MITNC-1.0
```

---

## Deploy | 部署

Ubuntu 24.04 LTS · Python 3.12 · PM2

首次部署使用 `ubuntu` 用户。项目独立运行，无需网页或行情数据中心。

**1　上传**

在 Windows 项目目录打开 PowerShell。将 `SERVER_IP` 换成服务器地址。仅向自己的服务器上传配置，首次连接先核对主机指纹。

```powershell
$server = "ubuntu@SERVER_IP"
ssh $server 'umask 077 && mkdir /home/ubuntu/binance-equity-monitor'
if ($LASTEXITCODE -eq 0) {
    scp -r core main.py config.toml requirements.txt startup.json "${server}:/home/ubuntu/binance-equity-monitor/"
}
```

确认上传成功后执行 `ssh $server`。若目录已存在，先核对旧配置和 `data/`，上面的命令不会覆盖它们。

**2　安装**

以下命令在服务器上执行。已安装 PM2 的机器沿用原环境。

```bash
cd /home/ubuntu/binance-equity-monitor
chmod 600 config.toml
sudo apt-get update
sudo apt-get install -y python3-venv fonts-noto-cjk ca-certificates
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
if ! command -v pm2 >/dev/null; then
    sudo apt-get install -y nodejs npm && sudo npm install -g pm2
fi
```

**3　配置与自检**

若凭据为空，在服务器执行 `nano config.toml`，在 `[credentials]` 填写母账户只读密钥和企业微信群机器人完整地址。仅允许服务器出口 IP，关闭交易和提现。勿提交凭据。

`BINANCE_API_KEY`、`BINANCE_API_SECRET`、`WECOM_WEBHOOK` 可覆盖配置。密钥成对设置。

```bash
.venv/bin/python main.py check
```

核对 `webhook=format-ok`、账户数量、`markets=5`、`positions=True`、`transfers=True` 及三张图的字节数。自检只在内存中制图，机器人仅校验地址格式。若有缺项，先核对权限、时钟和网络。

**4　常驻**

```bash
pm2 start startup.json
pm2 status
pm2 startup
```

首次启用开机自启时，复制并执行 `pm2 startup` 输出的整条 `sudo` 命令。若同一用户已配置 PM2 自启，可跳过此步。确认进程列表后保存。

```bash
pm2 save
pm2 logs binance-equity-monitor --lines 30 --nostream
```

状态为 `online` 后可关闭 SSH。首次只有一个权益点。首轮核对日志中的 `snapshot` 和 `complete`，并确认群内收到三张图和摘要。

---

## Operation | 运行

| 项目 | 行为 |
|---|---|
| `enabled_hour_offsets = ["10m"]` | 每小时第 10 分钟采样。行情取最近已收盘的现货小时线。 |
| `send_hours = []` | 每小时推送。改为 `[8, 12, 20]` 仅在这三个小时发送，其他时段照常记账。 |
| `send_text = true` | 附权益摘要，生成失败时尝试告警。关闭后仅发图片。 |
| `[accounts]` | 留空自动发现全部子账户。用 `"别名" = "邮箱"` 限定范围。 |
| `pm2 restart binance-equity-monitor` | 修改配置后重启。 |
| `pm2 stop binance-equity-monitor` | 暂停采样。 |
| `data/equity.sqlite3` | 账户历史、行情缓存与发送进度。升级保留此文件，定期用 SQLite 在线备份。 |

`.venv/bin/python main.py once` 立即记录一次并保存三张图，不推送。常驻时只启动一个 `run` 进程。从 `equity-monitor` 或 `portfolio-report` 迁移时，先停旧进程，备份并沿用 `data/`，保留账户别名。在新路径重建 `.venv`，仅启动新进程。

---

## Continuity | 连续性

- **账户**　汇总子账户现货、全仓杠杆净资产和合约保证金余额，含浮盈亏。母账户资产不计入。账户组变化时另起曲线，旧记录保留。
- **划转**　按前一期净值调整份额，组内互转在组合层面相抵。每轮复核上期并轮流补查缺失区间。`partial` 表示曲线暂从最近缺口后起算。直接链上充提仍可能影响净值。`raw` 或 `unadjusted` 表示无法按份额核算，图中为原始权益变化。
- **停机**　恢复后按下一采样时点接续，补查可得的划转及行情。缺失的历史权益留空。采样不等待策略调仓完成。
- **推送**　限流或连接建立前失败最多重试两次。已确认和回执不明的消息均不重发。重启后续发最新一批的未发项，一小时后过期。遇到 `uncertain` 或 `failed` 时核对群消息和日志。

---

## Encoding | 编码

UTF-8, no BOM, LF line endings. · UTF-8，无 BOM，LF 换行。

---

## License | 许可

[MITNC-1.0](LICENSE)

Fonts · 字体　[Inter](core/fonts/inter-OFL.txt) · [JetBrains Mono](core/fonts/jetbrainsmono-OFL.txt) · SIL OFL 1.1
