# Quick Start

## 在线音乐音源配置

本项目的在线音乐支持两类兼容 JS 音源，分别放在：

- `data/music_sources/musicfree/`：放入兼容协议的 `.js` 音源文件，启动时自动加载。
- `data/music_sources/lx/`：放入另一类兼容协议的 `.js` 音源文件，启动时自动加载（部分音源可能不兼容，见启动日志）。

**依赖**：

- 需要 Node.js 18 及以上。
- 首次使用需要：

```
cd app/music/online/js_bridge
npm install
```

**注意**：

- `data/music_sources/` 已加入 .gitignore，不会提交到仓库。
- 音源文件来自第三方，本项目不为其内容负责。
- VIP 歌曲可能无法播放。

### Windows CMD 中文显示

如果启动日志里中文显示为乱码（如 `鍒濆鍖?`），在运行 `main.py` 前先执行：

```
chcp 65001
```

这会把 cmd 切到 UTF-8 代码页；也可以直接使用 Windows Terminal（默认 UTF-8）。
