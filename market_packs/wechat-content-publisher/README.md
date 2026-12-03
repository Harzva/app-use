# 微信内容发布包（视频号 + 公众号）

- **插件 ID**: `wechat-content-publisher`
- **信任等级**: `official`
- **版本**: `1.0.0`
- **分类**: `content-publishing`

## 包含工作流（5 条）

1. `wf-wechat-channels-publish-video` — 视频号发布短视频（`channels_runner` · `publish-video`）
2. `wf-wechat-channels-publish-images` — 视频号发布图文（`channels_runner` · `publish-images`）
3. `wf-wechat-channels-post-comment` — 视频号发表/回复评论（`channels_runner` · `post-comment`）
4. `wf-wechat-mp-publish-article` — 公众号发布长文（`mp_runner` · `publish-article`，优先 `md2wechat sync-md`，无 API 凭据自动回退 `ego-browser`）
5. `wf-wechat-mp-publish-pictures` — 公众号发布图片/贴图消息（`mp_runner` · `publish-pictures`）

## 安全与风控门禁

- **Fail-Closed 三段式模式**：`shadow`（离线校验，不启动浏览器）-> `prepublish`（`confirmLive=false`，仅上传/填写草稿并截图，绝不点击发布）-> `live`（仅当 `confirmLive=true` 才执行提交）。
- **绝不绕过登录或验证码**：检测到扫码登录、滑块或安全验证时立即调用 `task.handOff()` 移交人工处理。
- **面向用户文案自检**：自动拦截工程开发备注词（如 `Google Flow 生成`、`Gemini TTS`、`1080p`、`NEW RELEASE`、`测试版`）与超限短标题（视频号短标题需 6–16 字）。
