[app]
title = LY5000D电表监控
package.name = ly5000d
package.domain = cn.fengfan.meter
source.dir = .
source.include_exts = py
version = 1.0
requirements = python3,kivy==2.3.0
orientation = portrait
fullscreen = 0
android.permissions = INTERNET,ACCESS_NETWORK_STATE
android.api = 34
android.minapi = 24
android.archs = arm64-v8a
android.allow_backup = 1
android.accept_sdk_license = True

# 固定 python-for-android 版本，配套 Kivy 2.3.0 / Python 3.11
p4a.branch = v2024.01.21

[buildozer]
log_level = 2
warn_on_root = 0
