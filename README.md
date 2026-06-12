# StartupAdvisor

Windows 启动项管理 GUI。双击打开后可以查看开机/登录启动项，并用保守规则提示哪些项目可以关闭。

## 功能

- 扫描当前用户和系统 `Run` 注册表启动项
- 扫描用户/公共启动文件夹
- 扫描登录/开机触发的第三方计划任务
- 按“可以关闭 / 谨慎关闭 / 建议保留 / 需判断”给出建议
- 支持关闭启动项并自动备份
- 支持从备份恢复启动项
- 普通权限启动；需要系统权限的项目在操作时单次弹 UAC

## 下载

在 GitHub Releases 中下载 `StartupAdvisor.exe`，双击运行即可。

## 本地构建

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\build.ps1
```

构建产物会输出到：

```text
dist\StartupAdvisor.exe
```

## 备份位置

关闭启动项时，备份写入：

```text
%LOCALAPPDATA%\StartupAdvisor\backups.json
```

启动文件夹项目会移动到：

```text
%LOCALAPPDATA%\StartupAdvisor\disabled\
```

## 安全边界

这个工具只管理开机/登录自启动项。它不会卸载软件、不会结束正在运行的程序、不会删除用户文件，也不会清空回收站。
