# WeChatBot Workflow Plugin Market 贡献与发布指南

欢迎为 **WeChatBot 工作流插件市场** 贡献插件！你可以将日常沉淀的 App-Use 自动化流程打包成独立 `.zip` 插件，提交到社区目录，或托管在团队私有镜像源中按需安装。

## 1. 目录结构与信任等级（Trust Tiers）

| 目录 | `trustTier` | 说明 |
| --- | --- | --- |
| `market_packs/<plugin-id>/` 或 `market_packs/official/<plugin-id>/` | `official` | 官方维护与签名发布的核心插件（如 `wechat-content-publisher`） |
| `market_packs/community/<plugin-id>/` | `community` | 社区 PR 投稿、通过结构与安全校验的公开插件 |
| 本地打包导入 / 未在官方索引声明的第三方源 | `local` / `community` | 个人或团队私有源按需导入的插件 |

## 2. 插件包最小结构

```text
<plugin-id>/
├── manifest.json          # 必须：schema == "wechatbot.workflow-plugin/1"
├── README.md              # 推荐：用途、参数说明与安全提示
└── workflows/
    └── <workflow-id>.json # 1 个或多个标准 App-Use 工作流 JSON
```

- 纯声明式插件（仅使用已有桌面/App-Use 步骤，不含自定义 `runners`）请将 `"permissions"` 设为空数组 `[]`，安装时无需额外高危权限审批。
- 若包含 `runners/` 脚本，必须在 `manifest.json` 的 `permissions` 与 `runners` 中显式声明，且**严禁绕过登录二维码、验证码或平台安全门禁**。

## 3. 一键打包与校验

### 方式 A：CLI 打包与校验

```bash
# 1. 将已有工作流打包为标准社区插件 .zip（自动生成 manifest.json、catalogEntry 与投稿 Markdown）
wechat-bot market package \
  --plugin-id my-daily-digest \
  --name "每日摘要助手" \
  --author "YourName" \
  --workflow-id wf_example_123

# 2. 校验插件包结构、Zip-Slip 防护与秘钥/PII 脱敏
wechat-bot market validate --zip-path /path/to/my-daily-digest-1.0.0.zip
```

### 方式 B：Web 控制台可视化打包

在控制台 **「App-Use 与智能工作台」 -> 「插件市场（按需扩展）」 -> 「打包我的工作流为插件 / 投稿市场」** 中勾选工作流，填写插件信息后点击 **「打包插件」**，即可直接复制生成的 `catalogEntry` 与 GitHub PR 模板，并点击 **「直接测试安装」**。

## 4. 向官方社区市场提交 PR

1. 将解压后的插件目录放到 `market_packs/community/<plugin-id>/`（切勿包含 API Key、个人 Cookie 或本机绝对路径）。
2. 在仓库根目录运行构建与索引生成脚本：

```bash
python3 scripts/build_market_packs.py
```

3. 确认生成了 `market_packs/dist/<plugin-id>-<version>.zip` 并更新了 `market_packs/index.json`（含准确 `sha256` 与 `sizeBytes`）。
4. 连同 `catalogEntry` 与打包器生成的验证信息提交 Pull Request 至 `Harzva/app-use`。

## 5. 托管私有团队插件源

任何静态 HTTP(S) 服务（GitHub Pages、S3、内网 Nginx）只要提供符合 `wechatbot.plugin-index/1` 规范的 `index.json` 及相对 `dist/<id>-<version>.zip`，即可在控制台 **「添加远端源」** 或通过 `wechat-bot market add-source <url>` 接入团队私有插件仓库。
