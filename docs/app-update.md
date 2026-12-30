# PetNest 应用安装包更新

## 用户侧入口

应用安装包更新与资源更新分开处理：

- 托盘中的“立即检查资源更新”只检查光标、倒计时和其他远程资源。
- Windows 和 macOS 安装版用户可以在「设置 → 应用与更新」中手动检查程序更新。
- 从 0.1.15 升级时，开启自动更新的安装版会在启动约 2.5 秒后尝试检查，之后每 30 分钟检查一次。距上次检查不足 30 分钟时会跳过本次后台检查。
- 手动检查不受上述间隔限制。检查、下载都在后台进行，重复点击不会创建第二个任务。

开启自动更新后，安装版会自动下载匹配当前平台的官方新版本，等待对话框、提醒和速记窗口关闭后再安装。安装包下载到用户临时目录，只有大小和 SHA-256 都匹配后才会交给独立更新宿主。Windows 0.1.5 及之后会先把 `PetNestUpdateHost.exe` 复制到专用临时目录，再等待 PetNest 退出并启动 Inno Setup。确认安装器结束后，无论安装成功、失败或取消都会重新启动 PetNest。首次从旧更新器迁移到 0.1.5 时，如果用户取消管理员授权，需要手动重新打开 PetNest。macOS updater 会再次检查 ZIP 路径、应用标识和代码签名，再以备份回滚方式替换当前 `PetNest.app`。网络失败、校验失败、取消或安装失败都会保留或恢复当前版本。

## GitHub Release 发布文件

主项目公开仓库的每个 Release 上传：

1. `PetNest-Setup-<version>.exe`
2. `app-update.json`
3. `PetNest-macOS-arm64-<version>.zip`
4. `app-update-macos-arm64.json`

示例（版本号应与安装器的 `AppVersion` 一致）：

```json
{
  "schema_version": 1,
  "version": "0.2.0",
  "platform": "windows-x64",
  "asset": {
    "url": "https://github.com/hhhhhhxq/PetNest/releases/download/v0.2.0/PetNest-Setup-0.2.0.exe",
    "size": 12345678,
    "sha256": "<64 个十六进制字符>"
  },
  "release_notes": "本版本修复了……"
}
```

客户端只接受 HTTPS 的 GitHub Release 地址、严格的新版本号、最大 512 MiB 的压缩包和 64 位 SHA-256。Windows 保留 `app-update.json` 兼容旧版本，Apple 芯片 Mac 使用 `app-update-macos-arm64.json`。

## Windows 构建

可以在 macOS 上通过 GitHub Actions 的 **Windows installer** 工作流发起构建；实际打包、安装和启动检查在 Windows runner 上执行。工作流仅生成 `windows-installer` 构建产物，不自动公开发布。

发布时先同步 `pyproject.toml`、`src/petnest/__init__.py` 和 `installer/PetNest.iss` 中的版本，添加对应的 `docs/release-notes-<version>.txt`，再提交并运行工作流。下载构建产物后核对 `app-update.json` 的版本、安装包大小和 SHA-256，然后将安装包与元数据一起上传到对应版本的 GitHub Release，并将正式版本设为 Latest。现有用户随后可通过「检查程序更新」获取它。

云端默认不包含本地 Firebase 配置；需要预置远程伙伴服务时，应另外配置构建凭据注入，不能将私有配置直接提交到仓库。

运行 `build_windows.bat` 会生成：

- `dist/PetNest/`：主程序 onedir 包；
- `dist/PetNestUpdateHost.exe`：不依赖 Qt、运行前复制到临时目录的独立等待/启动程序；
- `dist/installer/PetNest-Setup-<version>.exe`：Inno Setup 安装包。

发布前应计算安装包 SHA-256，将大小和摘要写入 `app-update.json`，再把两个文件一起上传到同一个 GitHub Release。安装器升级使用相同的 `AppId`，因此会覆盖程序文件但不会删除用户宠物库。

可以直接使用仓库内脚本生成元数据，避免手工抄写摘要：

```powershell
python tools/create_app_update_manifest.py `
  --version 0.2.0 `
  --installer dist/installer/PetNest-Setup-0.2.0.exe `
  --url https://github.com/hhhhhhxq/PetNest/releases/download/v0.2.0/PetNest-Setup-0.2.0.exe `
  --notes "本版本修复了……"
```

## macOS 构建

构建机需要安装 Xcode 命令行工具。发布脚本和本地构建脚本都会先编译并签名 `Contents/Helpers/PetNest Input.app`，再签名整个主应用。发布时仍只提供一个 ZIP。

用户在安装版中首次启用键盘互动时，PetNest 将组件安装到当前用户的 `~/Library/Application Support/PetNest/Input/v1/`。升级主程序时，同版本组件通过校验后继续使用。不要在主程序更新时清理这个目录。若需要改变监听组件或通信协议，应单独安排组件版本迁移并验证重新授权流程。只更新内置副本不会替换已有用户的组件。

正式版仅面向 Apple 芯片 Mac。使用 arm64 Python 运行 `./build_macos.sh` 会生成 ad-hoc 签名的 `dist/PetNest.app` 和可上传 Release 的 `dist/release/PetNest-macOS-arm64-<version>.zip`。当前构建机没有 Apple Developer 证书，因此该产物未公证；第一次安装仍可能需要在系统“隐私与安全性”中确认打开。应用内更新会校验 Release 摘要以及 ZIP 内 `.app` 的代码签名后再替换。
