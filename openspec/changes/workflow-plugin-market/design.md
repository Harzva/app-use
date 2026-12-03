# Technical Design: Open Workflow Plugin Market & Publisher Pack

## 1. Layered Architecture
```
Web Console (#tab-appuse Market Drawer) / CLI (`market`) / MCP (`market_*`) / HTTP (`/api/market/*`)
                                              │
                                              ▼
                       WeChatControlEngine (`wechat_control/engine.py`)
                                              │
                                              ▼
                   WorkflowPluginMarket (`wechat_control/workflow_market.py`)
          ┌──────────────────┬────────────────────────┬───────────────────────┐
          │ Catalog & Sources│ Zip & Security Gate    │ Self-Service Packager │
          │ official-default │ ZIP_SLIP_BLOCKED       │ strip machine state   │
          │ custom HTTP/file │ SHA256_MISMATCH        │ deterministic zip     │
          │ unreachable warn │ PERMISSION_APPROVAL    │ catalogEntry + PR md  │
          └────────┬─────────┴───────────┬────────────┴───────────┬───────────┘
                   └─────────────────────┼────────────────────────┘
                                         ▼
                     AppUseStudio (`wechat_control/app_use_studio.py`)
        - list_workflows(): local + enabled plugin workflows (`readonlyTemplate: True`)
        - delete_workflow(): rejects direct deletion of plugin templates
        - run_workflow(): `action == "plugin_runner"` -> `resolve_runner()` -> Node ESM
          (`--mode shadow|prepublish|live`, `HOME=/Users/mac`, `/Users/mac/.local/bin`,
           180s timeout, last-line JSON capture, `workflow_idempotency_ledger` on mutating live)
```

## 2. Persistence & Directory Layout
All market state resides under `data_dir` (defaulting to `app_use.store_path.parent`, keeping tests isolated from host user config):
- `plugins/<plugin_id>/`: Extracted plugin root (`manifest.json`, `workflows/*.json`, optional `runners/*.mjs`, `README.md`).
- `plugin_exports/`: Deterministic `.zip` bundles produced by `package_workflows_as_plugin()`.
- `plugin_market_state.json` (`wechatbot.plugin-market-state/1`): Atomically persisted via `atomic_write_json`; tracks custom registry `sources` and `installed` plugin records (`enabled`, `installedVersion`, `trustTier`, `sha256`, `grantedPermissions`, `installPath`, `manifest`).

## 3. Trust Tiers & Lifecycle
1. **Trust Tiers**:
   - `official`: Built-in `market_packs/index.json` packs maintained in-repo (e.g. `wechat-content-publisher`).
   - `community`: Community PR submissions under `market_packs/community/` or third-party HTTP/file registry indexes.
   - `local`: Locally packaged/imported `.zip` bundles or local directories.
2. **Lifecycle**:
   - `validate_plugin_zip` -> `install_plugin` (atomic staging + `os.replace` on upgrade) -> `toggle_plugin(enabled=False|True)` -> `uninstall_plugin` (`shutil.rmtree` with zero residue).
   - Pure declarative 0-permission community workflow packs install without a permission prompt; any pack declaring `permissions` or executable `runners` fails closed with `PERMISSION_APPROVAL_REQUIRED` until explicitly approved.

## 4. Security & Runtime Controls
- **Archive & Path Defense**: Rejects `..`, leading `/`, Windows drives, and zip symlinks (`stat.S_IFLNK`) with `ZIP_SLIP_BLOCKED`; rejects SHA-256 discrepancies with `SHA256_MISMATCH`.
- **Hygiene Check**: Scans text files inside zip for common secret/token patterns (`sk-...`, `ghp_...`, `AIza...`, `AKIA...`, `xox...`) and surfaces non-blocking warnings.
- **Runner Isolation**: `plugin_runner` steps are denied (`PLUGIN_RUNNER_DENIED`) on non-plugin workflows or disabled plugins, and require `grantedPermissions` to cover declared manifest permissions (`PLUGIN_PERMISSION_DENIED`).
- **Execution Safety Modes**:
  - `dry_run` / `shadow` -> `--mode shadow` (local validation only, preview recorded in `shadowPreviews`).
  - `live` without truthy `confirmLive` -> `--mode prepublish` (fills draft/prepublish state without final publish submit).
  - `live` with truthy `confirmLive` -> `--mode live` (records `workflow_idempotency_ledger` when `mutating: true`).
