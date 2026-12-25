<div align="center">
  <img src="assets/images/icon.png" alt="RailWatch 12306 Logo" width="96" height="96">
  <h1>RailWatch 12306</h1>
  <p><strong>本地运行的 12306 购票助手</strong></p>
  <p>准点起售 · 自动提交 · 自动候补 · 订单跟踪</p>
  <p>
    <a href="https://github.com/shyrel666/RailWatch-12306/releases/latest"><img src="https://img.shields.io/github/v/release/shyrel666/RailWatch-12306?style=flat-square&label=release&color=4c6ef5" alt="Latest release"></a>
    <a href="https://github.com/shyrel666/RailWatch-12306/releases"><img src="https://img.shields.io/github/downloads/shyrel666/RailWatch-12306/total?style=flat-square&color=2f9e44" alt="Downloads"></a>
    <img src="https://img.shields.io/badge/platform-Windows%20%7C%20macOS-495057?style=flat-square" alt="Platform: Windows | macOS">
    <a href="LICENSE"><img src="https://img.shields.io/github/license/shyrel666/RailWatch-12306?style=flat-square&color=868e96" alt="License"></a>
    <a href="https://github.com/shyrel666/RailWatch-12306/stargazers"><img src="https://img.shields.io/github/stars/shyrel666/RailWatch-12306?style=flat-square&color=f59f00" alt="GitHub stars"></a>
  </p>
  <p>
    <a href="https://github.com/shyrel666/RailWatch-12306/releases/latest"><strong>下载最新版</strong></a> ·
    <a href="#quick-start">三步开始</a> ·
    <a href="#screenshots">界面预览</a> ·
    <a href="#faq">常见问题</a> ·
    <a href="CHANGELOG.md">更新日志</a>
  </p>
</div>

<p align="center">
  <img src="docs/images/dashboard-v1.1.5.png" alt="RailWatch v1.1.5 仪表盘：当前行程、下一步与购票日历（演示数据）" width="100%">
</p>

把行程填好，剩下的交给 RailWatch：它在起售时刻准点查询，有票自动提交，无票自动候补，拿到订单号后持续跟踪状态，需要你付款时第一时间提醒。登录和支付始终在 12306 官方页面完成，所有数据只保存在你的电脑上。

<a id="features"></a>

## 功能亮点

<table>
  <tr>
    <td width="50%" valign="top">
      <h3>一次配置，随时复用</h3>
      路线、最多 5 个自定义出发日期、车次、席别和乘客一页填完。草稿自动保存，支持路线收藏和行程方案管理，并可导入和导出脱敏备份。
    </td>
    <td width="50%" valign="top">
      <h3>准点起售</h3>
      从购票日历一键套用行程日期与官方起售时间。支持可调提醒提前量、起售彩排、夜间维护休眠和定时停止。起售时可按官方预填购票，异常时回退常规查询。
    </td>
  </tr>
  <tr>
    <td valign="top">
      <h3>有票提交，无票候补</h3>
      按车型、时段、余票或出发站筛选，按历时排序并批量加车次。支持自动提交、多组合候补、接受新增列车和官网截止兑现时间，并显示官网预估成功率和预付款。
    </td>
    <td valign="top">
      <h3>订单不丢、不重复</h3>
      自动绑定官方订单号，重启后恢复核对，订单结果确认前拦截重复提交。显示已获取的官方倒计时、票价与座次信息，临期再次提醒，并可一键切到受控浏览器处理订单。
    </td>
  </tr>
  <tr>
    <td valign="top">
      <h3>及时提醒</h3>
      支持桌面通知、循环提示音与窗口置顶。外部渠道包括邮件（含 STARTTLS）、Server 酱、企业微信、Bark、ntfy、钉钉、飞书、PushPlus 和自定义 Webhook。
    </td>
    <td valign="top">
      <h3>安全可控</h3>
      登录核验和支付由你在官方页面完成，配置与记录保存在本机。RailWatch 本身不收集使用统计。驱动工具和外部通知的数据使用见<a href="PRIVACY.md">隐私说明</a>。
    </td>
  </tr>
</table>

### 支持的席别

| 席别 | 余票提醒 | 自动提交 | 自动候补 |
| --- | :---: | :---: | :---: |
| 二等座、一等座 | ✓ | ✓ | ✓ |
| 硬座、软座 | ✓ | ✓ | ✓ |
| 硬卧、软卧 | ✓ | ✓ | ✓ |
| 商务座、特等座、无座、高级软卧、动卧 | ✓ | — | — |

卧铺的上、中、下铺由官网分配。

<a id="screenshots"></a>

## 界面预览

<table>
  <tr>
    <td width="33%" align="center" valign="top">
      <a href="docs/images/trip-setup-v1.1.5.png"><img src="docs/images/trip-setup-v1.1.5.png" alt="行程设置" width="100%"></a>
      <br><sub><b>行程设置</b> · 路线、席别、乘客与策略</sub>
    </td>
    <td width="33%" align="center" valign="top">
      <a href="docs/images/monitor-v1.1.5.png"><img src="docs/images/monitor-v1.1.5.png" alt="购票监控（深色主题）" width="100%"></a>
      <br><sub><b>购票监控</b> · 实时查询结果（深色主题）</sub>
    </td>
    <td width="33%" align="center" valign="top">
      <a href="docs/images/order-center-v1.1.5.png"><img src="docs/images/order-center-v1.1.5.png" alt="订单中心" width="100%"></a>
      <br><sub><b>订单中心</b> · 订单状态与候补详情</sub>
    </td>
  </tr>
</table>

<a id="download"></a>

## 下载安装

前往 [Releases](https://github.com/shyrel666/RailWatch-12306/releases/latest) 下载安装包。安装包已内置运行环境，只需额外安装 **Google Chrome**。

| 平台 | 安装包 | 更新方式 |
| --- | --- | --- |
| Windows 10/11 | `RailWatch-12306-<版本>-x64.exe` | 应用内自动下载，点击「立即重启安装」 |
| macOS 12+（Apple 芯片） | `RailWatch-12306-<版本>-arm64.dmg` | 应用内提示新版本，点击「前往下载」 |
| macOS 12+（Intel 芯片） | `RailWatch-12306-<版本>-x64.dmg` | 同上 |

<details>
<summary><b>macOS 安装说明</b></summary>

<br>

1. **选择版本**：「苹果菜单 → 关于本机」中芯片为 Apple M 系列选 `arm64.dmg`，Intel 选 `x64.dmg`。
2. **安装**：打开 DMG，把 RailWatch 12306 拖入「应用程序」。
3. **首次打开**：安装包暂未经 Apple 公证，系统会提示无法验证开发者。先尝试打开一次，再到「系统设置 → 隐私与安全性」点击「仍要打开」；也可以在终端执行：

   ```bash
   xattr -dr com.apple.quarantine "/Applications/RailWatch 12306.app"
   ```

4. **钥匙串授权**：通知渠道的密钥保存在系统钥匙串中。升级后首次启动可能弹出授权框（发起程序为 `railwatch_runtime`），选择「始终允许」即可。
5. **升级**：下载新的 DMG 覆盖安装，配置和订单记录会保留。

</details>

<a id="quick-start"></a>

## 三步开始

1. **准备环境**：打开「系统设置」，点击「检查环境」，再点击「打开登录」在 12306 官方页面登录。
2. **填写行程**：在「行程设置」中选择路线、日期、车次、席别和乘客，点击「查询余票」确认结果。需要抢起售票时，在「定时启动」中一键套用起售时间。
3. **开始监控**：按需开启自动提交或自动候补，然后在「购票监控」中点击「启动监控」。收到提醒后，到官方页面完成支付即可。

<a id="faq"></a>

## 常见问题

<details>
<summary><b>能保证买到票吗？</b></summary>

不能。RailWatch 帮你更快、更稳定地发现余票并完成提交，但是否有票、候补能否兑现由 12306 决定。
</details>

<details>
<summary><b>需要提供 12306 账号密码吗？</b></summary>

不需要。你在受控的 Chrome 窗口中、于官方页面登录，RailWatch 不读取也不保存你的 12306 密码。
</details>

<details>
<summary><b>支付怎么完成？</b></summary>

订单进入待支付后，RailWatch 会通过桌面通知和你配置的渠道提醒你，并保留付款页面。支付始终由你在官方页面完成。
</details>

<details>
<summary><b>关闭窗口后还会继续监控吗？</b></summary>

在「系统设置 → 运行偏好」中开启「关闭到托盘」，关闭窗口后监控会在后台继续。
</details>

<details>
<summary><b>中途退出或电脑重启，订单会丢吗？</b></summary>

订单记录和已获取的官方订单号保存在本机。重新打开后，点击「继续核对」只会核实原订单，不会再次提交。如果看到「历史订单尚未核实」，请在「订单中心」点击「查看历史风险」，逐项对照 12306 官网的订单详情。核实前请保留本地数据，软件会暂停自动提交和自动候补。
</details>

<details>
<summary><b>官方购票信息预填有什么使用条件？</b></summary>

请提前登录并启动监控。使用「定时开始」时，如果启用了自动提交或自动候补，软件会先核对已购行程。开始核对时距设定时间不足 2 分钟，本次任务会停止。只监控余票不受此限制。

同时开启「定时开始」与「自动提交」，浏览器时区为北京时间（`UTC+8`），且准备预填时距起售至少 90 秒，RailWatch 才会尝试填写或复用 12306 官方预填单。请指定车次，选择支持自动提交的席别，并确保乘客均购买成人票。软件会保留账号内其他乘车人的既有预填单。遇到冲突或未及时解锁时，软件会回到常规余票查询，购票监控会显示原因。

全部预填候选确认售罄且开启自动候补时，软件会切回余票页执行候补。官方预填确认弹窗暂不支持自选靠窗或过道。如需在常规表单选座，可在「行程设置 → 自动化」中关闭「官方预填加速」。
</details>

<details>
<summary><b>ChromeDriver 从哪里下载？</b></summary>

点击「检查环境」或「下载 ChromeDriver」时，RailWatch 会按本机 Chrome 主版本选择驱动。已内置该版本和平台 SHA-256 摘要时，可从国内镜像下载并校验。其他版本直接从 Google 官方 HTTPS 地址下载并校验对象完整性。安装前还会核对驱动报告的完整版本号。如需离线或使用自备驱动，也可将对应版本的 `chromedriver.exe`（Windows）或 `chromedriver`（macOS）直接放入应用数据目录，再点击「检查环境」。未指定可用驱动时，Selenium Manager 也可能查找或下载驱动。
</details>

<details>
<summary><b>通知设置无法读取，如何恢复？</b></summary>

如果文件被占用，解除占用后再次保存，RailWatch 会先读回原设置。如果提示配置损坏或凭据无法解密，请重新填写通知设置并保存。手动删除损坏的 `notification_settings.json` 后也可以直接保存，无需重启。
</details>

## 参与贡献

欢迎提交 [Issue](https://github.com/shyrel666/RailWatch-12306/issues) 与 Pull Request，开始前请阅读[贡献指南](CONTRIBUTING.md)；安全问题请按[安全策略](SECURITY.md)报告。反馈时请隐去姓名、证件号和订单号。

## 许可与声明

本项目采用 [MIT License](LICENSE)。RailWatch 12306 不是 12306 官方产品，与中国铁路无关联；请遵守 12306 用户协议与网站规则，订单状态以官方页面为准。
