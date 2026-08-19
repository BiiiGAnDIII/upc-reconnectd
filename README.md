# upc-reconnectd

中国石油大学（华东）校园网自动重连服务。支持 Linux 有线网络和 Windows WLAN，
并可在 Clash Verge/Mihomo TUN 环境下将 Windows 探测与认证流量绑定到物理网卡。

要求 Python 3.10 或更高版本，无第三方运行依赖。

## Linux

```bash
sudo bash deploy/install.sh
sudo python3 /opt/upc-reconnectd/deploy/configure_credentials.py
sudo systemctl enable --now upc-reconnectd.service
```

查看状态和日志：

```bash
PYTHONPATH=/opt/upc-reconnectd/src python3 -m upc_reconnectd status --json
sudo journalctl -u upc-reconnectd.service -f
```

## Windows

先确认 WLAN 的接口索引和名称：

```powershell
Get-NetAdapter | Sort-Object ifIndex
```

在项目根目录配置并安装：

```powershell
$env:PYTHONPATH = "$PWD\src"
python -m upc_reconnectd.windows_cli configure --interface-index 12 --interface-alias WLAN
powershell -NoProfile -ExecutionPolicy Bypass -File .\deploy\install_windows.ps1
```

查看状态和日志：

```powershell
$env:PYTHONPATH = "$env:LOCALAPPDATA\upc-reconnectd\app\src"
python -m upc_reconnectd.windows_cli status
Get-Content "$env:LOCALAPPDATA\upc-reconnectd\logs\service.log" -Tail 100 -Wait
```

## 邮件通知

邮件通知默认关闭。Linux 运行
`sudo python3 /opt/upc-reconnectd/deploy/configure_mail.py`，Windows 运行
`python -m upc_reconnectd.windows_cli configure-mail` 完成配置。

## 安全边界

- 认证请求仅发送到内置的 UPC 门户地址，不使用系统 HTTP 代理；
- 物理断网、未知重定向或缺少客户端地址时不会提交凭据；
- 登录成功后再次验证外网连接，单次掉线最多提交三次；
- Linux 使用 systemd credentials，Windows 使用当前用户作用域的 DPAPI。

校园门户使用 HTTP。程序可以限制凭据的发送目标和网络路径，但无法为门户增加端到端加密。

## 开发

```bash
python -m pip install -e ".[dev]"
python -m ruff check . && python -m ruff format --check .
python -m pytest -q
python -m build
```

项目采用 [MIT License](LICENSE)。
