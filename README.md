# calibre koreader sync server

这是一个可运行的 calibre 插件骨架（纯标准库实现），内置 KOReader Sync 核心接口，包含：

- 启动本地 HTTP 服务（`127.0.0.1`）
- 停止服务
- 端口配置（插件设置）
- 健康检查（`/healthstatus`）
- KOReader 用户注册、鉴权、进度写入与读取

## 文件结构

- `src/__init__.py`：插件元信息与 `InterfaceActionBase`
- `src/ui.py`：`InterfaceAction`，挂载菜单与生命周期
- `src/webserver.py`：HTTP 服务启动/停止控制器（标准库）
- `src/config.py`：端口配置持久化
- `src/plugin-import-name-min_flask_ia.txt`：多文件插件必需

## 打包

在项目根目录执行：

```bash
python3 package_plugin.py
```

## 安装

方式一（命令行）：

```bash
calibre-customize -b /absolute/path/to/src
```

方式二（GUI）：

`Preferences -> Plugins -> Load plugin from file`，选择打包出来的 zip 文件。

## 使用

在 calibre 工具栏点击 `calibre koreader sync server`：

- `启动服务`
- `健康检查`
- `停止服务`
- `插件设置`（修改端口）

## 依赖说明

该骨架不依赖 Flask 或其他第三方 Web 框架，使用 Python 标准库：

- `http.server.ThreadingHTTPServer`
- `http.server.BaseHTTPRequestHandler`
