import fs from "node:fs";
import path from "node:path";
import { spawnSync } from "node:child_process";
import {
  EGO_BROWSER_BIN,
  MARKDOWN_EXTENSIONS,
  MD2WECHAT_BIN,
  REAL_HOME,
  buildToolEnv,
  checkCopyHygiene,
  emitJsonAndExit,
  makeScreenshotPath,
  parseCliArgs,
  parseImagePaths,
  runEgoBrowserScript,
  validateImageFiles,
} from "./common.mjs";

const SUPPORTED_COMMANDS = new Set(["publish-article", "publish-pictures"]);

function parseDotEnvFile(filePath) {
  const out = {};
  if (!fs.existsSync(filePath)) return out;
  try {
    const text = fs.readFileSync(filePath, "utf-8");
    for (const rawLine of text.split(/\r?\n/)) {
      const line = rawLine.trim();
      if (!line || line.startsWith("#")) continue;
      const eq = line.indexOf("=");
      if (eq <= 0) continue;
      const key = line.slice(0, eq).trim();
      let val = line.slice(eq + 1).trim();
      if ((val.startsWith('"') && val.endsWith('"')) || (val.startsWith("'") && val.endsWith("'"))) {
        val = val.slice(1, -1);
      }
      if (key) out[key] = val;
    }
  } catch {
    // ignore unreadable .env
  }
  return out;
}

function detectMpCredentials() {
  const candidateFiles = [
    path.join(process.cwd(), ".env"),
    path.join(REAL_HOME, ".config", "md2wechat", ".env"),
    path.join(REAL_HOME, ".env"),
    "/Volumes/SanDisk/WeChatBot/.env",
  ];
  const mergedEnv = {};
  let source = "";
  for (const fp of candidateFiles) {
    const parsed = parseDotEnvFile(fp);
    const id = parsed.WECHAT_APP_ID || parsed.WECHAT_APPID || "";
    const sec = parsed.WECHAT_APP_SECRET || parsed.WECHAT_APPSECRET || "";
    if (id && sec) {
      Object.assign(mergedEnv, parsed);
      source = fp;
      break;
    }
  }
  const appId = process.env.WECHAT_APP_ID || process.env.WECHAT_APPID || mergedEnv.WECHAT_APP_ID || mergedEnv.WECHAT_APPID || "";
  const appSecret =
    process.env.WECHAT_APP_SECRET ||
    process.env.WECHAT_APPSECRET ||
    mergedEnv.WECHAT_APP_SECRET ||
    mergedEnv.WECHAT_APPSECRET ||
    "";
  const configured = Boolean(appId && appSecret);
  if (!source && configured) source = "process.env";
  return {
    configured,
    source,
    envPatch: configured
      ? {
          WECHAT_APP_ID: appId,
          WECHAT_APPID: appId,
          WECHAT_APP_SECRET: appSecret,
          WECHAT_APPSECRET: appSecret,
        }
      : {},
  };
}

function extractTitleFromMarkdown(markdown, fallbackName) {
  const fm = markdown.match(/^---\r?\n([\s\S]+?)\r?\n---/);
  if (fm) {
    const tm = fm[1].match(/^title:\s*(.+)$/m);
    if (tm && tm[1].trim()) return tm[1].trim().replace(/^["']|["']$/g, "");
  }
  const h1 = markdown.match(/^#\s+(.+)$/m);
  if (h1 && h1[1].trim()) return h1[1].trim();
  return fallbackName;
}

function validateMpPayload(command, mode, payload) {
  const warnings = [];
  if (command === "publish-article") {
    const markdownPath = String(payload.markdownPath || "").trim();
    const explicitTitle = String(payload.title || "").trim();
    const theme = String(payload.theme || "default").trim() || "default";
    const preferApi = String(payload.preferApi ?? "true").trim().toLowerCase() !== "false";
    const hasAny = Boolean(markdownPath || explicitTitle);

    if (mode === "shadow" && !hasAny) {
      return {
        ok: true,
        templateOnly: true,
        warnings: ["未传入实参，已完成公众号长文发布模板与后端探测影子预检。"],
        normalized: { markdownPath: "", title: "", theme, preferApi },
      };
    }
    if (!markdownPath) {
      return { ok: false, error_code: "MISSING_REQUIRED_PARAM", error: "缺少必填参数 markdownPath" };
    }
    const absMd = path.resolve(markdownPath);
    if (!fs.existsSync(absMd)) {
      return { ok: false, error_code: "FILE_NOT_FOUND", error: `Markdown 文件不存在: ${absMd}` };
    }
    const stat = fs.statSync(absMd);
    if (!stat.isFile() || stat.size <= 0) {
      return { ok: false, error_code: "INVALID_FILE", error: `Markdown 文件无效或为空: ${absMd}` };
    }
    const ext = path.extname(absMd).toLowerCase();
    if (!MARKDOWN_EXTENSIONS.has(ext)) {
      return { ok: false, error_code: "UNSUPPORTED_DOCUMENT_FORMAT", error: `不支持的文稿格式 ${ext}: ${absMd}` };
    }
    const markdownText = fs.readFileSync(absMd, "utf-8");
    const resolvedTitle = explicitTitle || extractTitleFromMarkdown(markdownText, path.basename(absMd, ext));
    const hygiene = checkCopyHygiene({ title: resolvedTitle, markdownBody: markdownText });
    if (!hygiene.ok) {
      return {
        ok: false,
        error_code: "COPY_HYGIENE_BLOCKED",
        error: `文章含内部工程/禁用词: ${hygiene.violations.map((v) => `${v.field}:${v.rule}`).join(", ")}`,
        violations: hygiene.violations,
      };
    }
    return {
      ok: true,
      templateOnly: false,
      warnings,
      markdownBytes: stat.size,
      markdownText,
      normalized: {
        markdownPath: absMd,
        title: resolvedTitle,
        theme,
        preferApi,
      },
    };
  }

  // publish-pictures
  const imagePaths = parseImagePaths(payload.imagePaths);
  const title = String(payload.title || "").trim();
  const caption = String(payload.caption || "").trim();
  const hasAny = Boolean(imagePaths.length || title || caption);

  if (mode === "shadow" && !hasAny) {
    return {
      ok: true,
      templateOnly: true,
      warnings: ["未传入实参，已完成公众号图片/贴图消息模板影子预检。"],
      normalized: { imagePaths: [], title: "", caption: "" },
    };
  }
  if (!imagePaths.length) {
    return { ok: false, error_code: "MISSING_REQUIRED_PARAM", error: "缺少必填参数 imagePaths" };
  }
  if (!title) {
    return { ok: false, error_code: "MISSING_REQUIRED_PARAM", error: "缺少必填参数 title" };
  }
  const hygiene = checkCopyHygiene({ title, caption });
  if (!hygiene.ok) {
    return {
      ok: false,
      error_code: "COPY_HYGIENE_BLOCKED",
      error: `文案含内部工程/禁用词: ${hygiene.violations.map((v) => `${v.field}:${v.rule}`).join(", ")}`,
      violations: hygiene.violations,
    };
  }
  const imgCheck = validateImageFiles(imagePaths);
  if (!imgCheck.ok) {
    return { ok: false, error_code: imgCheck.errorCode, error: imgCheck.error };
  }
  return {
    ok: true,
    templateOnly: false,
    warnings,
    imageCount: imgCheck.files.length,
    normalized: {
      imagePaths: imgCheck.files.map((f) => f.path),
      title,
      caption,
    },
  };
}

function buildMpEgoScript(command, mode, normalized, bodyText, screenshotPath) {
  const cfg = {
    spaceName: "wechatbot-mp-publisher",
    command,
    mode,
    targetUrl: "https://mp.weixin.qq.com/",
    screenshotPath,
    payload: normalized,
    bodyText,
  };

  return `
const CFG = ${JSON.stringify(cfg)};

async function openSpace() {
  const entry = (await listTaskSpaces()).find((s) => s.name === CFG.spaceName);
  const task = !entry
    ? await taskSpace(CFG.spaceName)
    : entry.ownership === "user"
      ? await claimTaskSpace(entry.id)
      : entry.ownership === "agentDelegatedToUser"
        ? await takeOverTaskSpace(entry.id)
        : await taskSpace(CFG.spaceName);
  let page = (await task.pages())[0];
  if (!page) {
    const tabs = await task.tabs();
    if (tabs[0]) {
      page = tabs[0].label ? task.page(tabs[0].label) : await task.adopt(tabs[0].page);
    } else {
      page = await task.newPage();
    }
  }
  return { task, page };
}

async function detectMpAuthGate(page) {
  return await page.evaluate(() => {
    const url = location.href;
    const text = (document.body?.innerText || "").slice(0, 4000);
    const hasToken = /[?&]token=\\d+/.test(url);
    const hasQr = Boolean(
      document.querySelector('img.login__type__container__scan__qrcode, .login_frame, #header_login_btn')
    );
    const hasVerify = Boolean(
      document.querySelector('#tcaptcha_transform_dy, iframe[src*="captcha"], .weui-desktop-dialog__wrp')
    );
    const gateWords = ["扫码登录", "请使用微信扫一扫", "账号密码登录", "安全验证"];
    const matched = gateWords.find((w) => text.includes(w)) || "";
    if (!hasToken || hasQr || hasVerify || matched) {
      return { url, hasToken, hasQr, hasVerify, matched };
    }
    return null;
  });
}

async function clearAndPaste(page, text) {
  await page.keyboard.press("ControlOrMeta+a");
  await page.keyboard.press("Backspace");
  await page.keyboard.paste(text);
}

async function fillBySelectors(page, selectors, text) {
  for (const sel of selectors) {
    try {
      await page.click(sel, { timeout: 2500 });
      await clearAndPaste(page, text);
      return sel;
    } catch {
      // try next
    }
  }
  return "";
}

async function uploadImages(page, files, triggers) {
  try {
    await page.setInputFiles("input[type=file]", files);
    return "setInputFiles:input[type=file]";
  } catch {
    for (const sel of triggers) {
      try {
        const chooserPromise = page.waitForFileChooser({ timeout: 6000 });
        await page.click(sel, { timeout: 2500 });
        const chooser = await chooserPromise;
        await chooser.setFiles(files);
        return "fileChooser:" + sel;
      } catch {
        // try next
      }
    }
  }
  throw new Error("未找到可用的公众号图片上传控件");
}

const { task, page } = await openSpace();
try {
  await page.goto(CFG.targetUrl, { waitUntil: "domcontentloaded", timeout: 30000 });
  await page.waitForTimeout(2500);

  const gate = await detectMpAuthGate(page);
  if (gate) {
    await page.screenshot({ path: CFG.screenshotPath });
    await task.handOff();
    console.log(JSON.stringify({
      ok: false,
      needsHuman: true,
      error_code: "AUTH_OR_SECURITY_GATE",
      mode: CFG.mode,
      command: CFG.command,
      url: gate.url,
      screenshotPath: CFG.screenshotPath,
      message: "检测到公众号后台登录二维码或安全验证门禁，已移交 Ego Lite 浏览器控制权（绝不绕过验证），请人工扫码后重试。"
    }));
  } else {
    const currentUrl = await page.url();
    const tokenMatch = currentUrl.match(/[?&]token=(\\d+)/);
    const token = tokenMatch ? tokenMatch[1] : "";
    const actions = [];

    if (CFG.command === "publish-article") {
      if (token) {
        const editorUrl = \`https://mp.weixin.qq.com/cgi-bin/appmsg?t=media/appmsg_edit_v2&action=edit&isNew=1&type=77&createType=0&token=\${token}&lang=zh_CN\`;
        await page.goto(editorUrl, { waitUntil: "domcontentloaded", timeout: 30000 });
        await page.waitForTimeout(2500);
        actions.push("open_article_editor");
      } else {
        await page.click('text="图文消息"', { timeout: 4000 });
        await page.waitForTimeout(2000);
        actions.push("click_new_article");
      }
      const titleSel = await fillBySelectors(page, [
        "#title",
        'input[placeholder*="请在这里输入标题"]',
        'textarea[placeholder*="请在这里输入标题"]',
      ], CFG.payload.title);
      actions.push("title:" + (titleSel || "not_found"));

      const bodySel = await fillBySelectors(page, [
        ".ProseMirror",
        "#edui1_iframeholder",
        'div[contenteditable="true"]',
      ], CFG.bodyText || "");
      actions.push("body:" + (bodySel || "not_found"));
    } else {
      // publish-pictures (图文/贴图/图片消息)
      if (token) {
        const picUrl = \`https://mp.weixin.qq.com/cgi-bin/appmsg?t=media/appmsg_edit_v2&action=edit&isNew=1&type=77&createType=8&token=\${token}&lang=zh_CN\`;
        await page.goto(picUrl, { waitUntil: "domcontentloaded", timeout: 30000 });
        await page.waitForTimeout(2500);
        actions.push("open_picture_editor");
      } else {
        await page.click('text="图片消息"', { timeout: 4000 });
        await page.waitForTimeout(2000);
        actions.push("click_new_pictures");
      }
      const uploadWay = await uploadImages(page, CFG.payload.imagePaths, [
        'text="上传图片"',
        'text="选择图片"',
        ".upload_area",
      ]);
      actions.push(uploadWay);
      await page.waitForTimeout(2500);

      const titleSel = await fillBySelectors(page, [
        "#title",
        'input[placeholder*="标题"]',
        'textarea[placeholder*="标题"]',
      ], CFG.payload.title);
      actions.push("title:" + (titleSel || "not_found"));

      if (CFG.payload.caption) {
        const capSel = await fillBySelectors(page, [
          ".ProseMirror",
          'textarea[placeholder*="描述"]',
          'div[contenteditable="true"]',
        ], CFG.payload.caption);
        actions.push("caption:" + (capSel || "not_found"));
      }
    }

    let draftSaved = false;
    let published = false;
    try {
      await page.click('button:has-text("保存为草稿")', { timeout: 3000 });
      draftSaved = true;
      actions.push("saved_draft");
      await page.waitForTimeout(1500);
    } catch {
      actions.push("save_draft_btn:not_clicked");
    }

    if (CFG.mode === "live") {
      for (const sel of ['button:has-text("发表")', 'button:has-text("群发")']) {
        try {
          await page.click(sel, { timeout: 3000 });
          published = true;
          actions.push("submitted:" + sel);
          await page.waitForTimeout(1500);
          break;
        } catch {
          // try next
        }
      }
    }

    await page.screenshot({ path: CFG.screenshotPath });
    const finalUrl = await page.url();
    await task.finish({ keep: CFG.mode === "prepublish" ? ["p1"] : [] });

    console.log(JSON.stringify({
      ok: true,
      mode: CFG.mode,
      command: CFG.command,
      channelBackend: "ego_browser",
      draftSaved,
      published,
      prepublishDraftOnly: CFG.mode === "prepublish",
      url: finalUrl,
      screenshotPath: CFG.screenshotPath,
      actions
    }));
  }
} catch (err) {
  try {
    await page.screenshot({ path: CFG.screenshotPath });
  } catch {}
  console.log(JSON.stringify({
    ok: false,
    error_code: "MP_BROWSER_ERROR",
    mode: CFG.mode,
    command: CFG.command,
    channelBackend: "ego_browser",
    screenshotPath: CFG.screenshotPath,
    error: err && err.message ? err.message : String(err)
  }));
}
`;
}

function runMd2WechatSync(normalized, creds, mode) {
  const args = ["sync-md", normalized.markdownPath, "--title", normalized.title];
  const proc = spawnSync(MD2WECHAT_BIN, args, {
    encoding: "utf-8",
    cwd: path.dirname(normalized.markdownPath),
    env: buildToolEnv({
      ...creds.envPatch,
      THEME: normalized.theme || "default",
    }),
    timeout: 90000,
  });
  const out = `${proc.stdout || ""}\n${proc.stderr || ""}`.trim();
  const mediaMatch = out.match(/Media ID:\s*([A-Za-z0-9_-]+)/i);
  if (proc.status !== 0) {
    return {
      ok: false,
      error_code: "MD2WECHAT_SYNC_FAILED",
      mode,
      command: "publish-article",
      channelBackend: "md2wechat_api",
      error: out.slice(-500) || `md2wechat exited with ${proc.status}`,
    };
  }
  return {
    ok: true,
    mode,
    runner: "mp_runner",
    command: "publish-article",
    channelBackend: "md2wechat_api",
    draftSynced: true,
    published: false,
    prepublishDraftOnly: mode === "prepublish",
    mediaId: mediaMatch ? mediaMatch[1] : "",
    title: normalized.title,
    theme: normalized.theme,
    note:
      mode === "live"
        ? "md2wechat sync-md 已将图文同步至公众号草稿箱；公众号群发需在后台或人工终审确认后执行。"
        : "prepublish 模式已通过 md2wechat sync-md 同步草稿，未触发群发。",
  };
}

function main() {
  let args;
  try {
    args = parseCliArgs(process.argv.slice(2));
  } catch (err) {
    emitJsonAndExit({
      ok: false,
      error_code: err.errorCode || "CLI_ARG_ERROR",
      error: err.message,
    });
    return;
  }

  if (!SUPPORTED_COMMANDS.has(args.command)) {
    emitJsonAndExit({
      ok: false,
      error_code: "UNSUPPORTED_COMMAND",
      error: `不支持的 command: ${args.command}（支持: publish-article | publish-pictures）`,
    });
    return;
  }

  const check = validateMpPayload(args.command, args.mode, args.payload);
  if (!check.ok) {
    emitJsonAndExit({
      ok: false,
      mode: args.mode,
      command: args.command,
      error_code: check.error_code,
      error: check.error,
      violations: check.violations || undefined,
    });
    return;
  }

  const md2wechatAvailable = fs.existsSync(MD2WECHAT_BIN);
  const egoAvailable = fs.existsSync(EGO_BROWSER_BIN);
  const creds = detectMpCredentials();
  const preferApi = args.command === "publish-article" && check.normalized.preferApi !== false;
  const channelBackend =
    preferApi && md2wechatAvailable && creds.configured ? "md2wechat_api" : "ego_browser";

  if (args.mode === "shadow") {
    emitJsonAndExit({
      ok: true,
      mode: "shadow",
      runner: "mp_runner",
      command: args.command,
      channelBackend,
      targetSite: "mp.weixin.qq.com",
      templateOnly: Boolean(check.templateOnly),
      md2wechatAvailable,
      md2wechatBinary: MD2WECHAT_BIN,
      mpCredentialsConfigured: creds.configured,
      mpCredentialsSource: creds.source || "",
      egoBrowserAvailable: egoAvailable,
      copyHygienePassed: true,
      markdownBytes: check.markdownBytes || undefined,
      imageCount: check.imageCount || undefined,
      normalized: check.normalized,
      warnings: check.warnings || [],
      previewSummary: `shadow 预检通过：mp_runner.${args.command} -> ${channelBackend}`,
    });
    return;
  }

  if (channelBackend === "md2wechat_api") {
    const apiRes = runMd2WechatSync(check.normalized, creds, args.mode);
    emitJsonAndExit(apiRes);
    return;
  }

  const screenshotPath = makeScreenshotPath(`mp-${args.command}-${args.mode}`);
  const script = buildMpEgoScript(
    args.command,
    args.mode,
    check.normalized,
    check.markdownText || "",
    screenshotPath
  );
  const res = runEgoBrowserScript(script);
  emitJsonAndExit({
    ...res,
    runner: "mp_runner",
    command: args.command,
    mode: args.mode,
    warnings: check.warnings || [],
  });
}

main();
