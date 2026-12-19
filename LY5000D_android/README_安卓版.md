# LY5000D 电表监控 · 安卓版（v1，轻量：总览 + 实时值）

经「有人异地组网」或现场 Wi-Fi，用手机读现场 4 块 LY5000D 电表。只读，不改电表。

## 手机怎么连到电表
- **异地远程（默认）**：手机装「有人异地组网」App，用账号 moxu_net2 加入网络 moxu_net，
  App 里地址填 `10.77.54.2`、端口 `20108`。在外网也能看。
- **现场 Wi-Fi**：手机连到和 G805P 同一局域网，地址改 `192.168.0.1`、端口 `20108`。

## 重要：同一时刻只能一个在读
G805P 的 485 是共享的。手机在读时，请把电脑上位机（v9）先「断开」，否则两边互相撞帧、都读不稳。
手机版适合人在外面临时看；长期值守还是用电脑版。

## 怎么拿到 APK

### 方式 A：GitHub 云端自动打包（推荐，不用动你电脑环境）
1. 新建一个 GitHub 仓库（私有也行），把本文件夹所有内容上传，**保留 `.github/workflows/build-apk.yml`**。
2. 推上去后，仓库 Actions 会自动开始构建（也可在 Actions 页点 “Build APK → Run workflow” 手动触发）。
3. 等约 20~40 分钟，构建完成后在那次运行页面底部 Artifacts 下载 `LY5000D-apk`，里面就是 debug APK。
4. 传到手机，允许「未知来源」安装即可。

### 方式 B：在电脑上本地打包（Linux / WSL）
```bash
pip install --user buildozer cython
sudo apt install -y zip unzip openjdk-17-jdk autoconf libtool pkg-config \
     zlib1g-dev libncurses-dev libffi-dev libssl-dev
cd 本文件夹
buildozer android debug      # 首次会下载 SDK/NDK，约 20~40 分钟
# 完成后 APK 在 bin/ 目录
```
Windows 直接 buildozer 不支持，需用 WSL(Ubuntu)。

## 用法
打开 App → 顶部填地址/端口（默认 10.77.54.2:20108）→ 点「连接」。
- 总览：4 块表各一张卡片，显示状态、有功功率、三相电压/电流、功率因数、频率、正向有功电能。
- 点卡片「详情」看该表全部实时量。
- 断线会自动重连；两块表之间自动清迟到帧（和电脑 v9 同样的修正）。

## 说明
- 3 号表电能是 12-17 清零后重新累计的，真实累计 = 536367 + 当前显示。
- 这是 debug 版 APK，能直接装用；上应用商店才需要签名发布版。
- 文件：main.py（界面）、modbus.py（通讯）、buildozer.spec（打包配置）、.github/workflows/build-apk.yml（云端打包）。
