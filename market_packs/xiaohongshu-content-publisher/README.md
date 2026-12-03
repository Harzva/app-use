# 小红书内容发布包（`xiaohongshu-content-publisher`）

面向小红书创作者服务平台（`creator.xiaohongshu.com`）的本地受控发布插件。

## 包含工作流

1. `wf-xhs-publish-video`：上传本地视频与可选 3:4 封面，填写标题、正文与话题标签；
2. `wf-xhs-publish-images`：上传多张本地图片，填写标题、正文与话题标签。

## 权限声明

- `ego_browser:creator.xiaohongshu.com`：通过本地已登录 Ego Lite 浏览器操作小红书创作服务平台；
- `cli:xhs-publisher`：调用 `/Users/mac/.local/bin/xhs-publisher` 执行 `validate-copy`（去 AI 味、字数、导流词、单音视频轨审计）与 `rate-status`（夜间静默窗与 24h/7d 频控台账校验）。

## 安全与人工门禁

- **`shadow` 模式**：仅做本地文件 `ffprobe` 检查、`xhs-publisher validate-copy` 与 `rate-status` 预检，不启动浏览器；
- **`prepublish` 模式（`confirmLive=false` 默认）**：在 Ego Lite 上传媒体、设置封面并填好标题正文与标签后截图停靠（或按 `saveDraft=true` 暂存草稿），绝不自动点击「发布」；
- **防绕过人工移交**：若遇到扫码登录、短信验证码或滑块等安全校验，立即截图并移交控制权给用户人工完成。
