import fs from "node:fs";
import { spawnSync } from "node:child_process";
import {
  EGO_BROWSER_BIN,
  FFPROBE_BIN,
  XHS_PUBLISHER_BIN,
  buildToolEnv,
  checkCopyHygiene,
  emitJsonAndExit,
  makeScreenshotPath,
  parseCliArgs,
  parseImagePaths,
  probeVideoFile,
  runEgoBrowserScript,
  validateImageFiles,
} from "./common.mjs";

const SUPPORTED_COMMANDS = new Set(["publish-video", "publish-images"]);

function charLength(str) {
  return Array.from(String(str || "").trim()).length;
}

function asBool(val, fallback = false) {
  if (typeof val === "boolean") return val;
  const norm = String(val ?? "").trim().toLowerCase();
  if (!norm) return fallback;
  return norm === "1" || norm === "true" || norm === "yes" || norm === "on";
}

function runXhsCliJson(args) {
  if (!fs.existsSync(XHS_PUBLISHER_BIN)) {
    return {
      ok: false,
      available: false,
      error_code: "XHS_PUBLISHER_NOT_FOUND",
      error: `未找到 xhs-publisher CLI: ${XHS_PUBLISHER_BIN}`,
    };
  }
  const proc = spawnSync(XHS_PUBLISHER_BIN, args, {
    encoding: "utf-8",
    env: buildToolEnv(),
    timeout: 20000,
    maxBuffer: 4 * 1024 * 1024,
  });
  const stdout = String(proc.stdout || "").trim();
  const stderr = String(proc.stderr || "").trim();
  let data = null;
  try {
    data = stdout ? JSON.parse(stdout) : null;
  } catch {
    data = null;
  }
  return {
    ok: proc.status === 0,
    available: true,
    status: proc.status,
    data,
    stdout,
    stderr,
  };
}

function validateXhsPayload(command, mode, payload) {
  const warnings = [];
  const title = String(payload.title || "").trim();
  const body = String(payload.body || "").trim();
  const hashtags = String(payload.hashtags || "").trim();
  const saveDraft = asBool(payload.saveDraft, false);

  if (command === "publish-video") {
    const videoPath = String(payload.videoPath || "").trim();
    const coverPath = String(payload.coverPath || "").trim();
    const hasAny = Boolean(videoPath || coverPath || title || body || hashtags);

    if (mode === "shadow" && !hasAny) {
      return {
        ok: true,
        templateOnly: true,
        warnings: ["未传入实参，已完成小红书视频发布模板与本地工具链影子预检。"],
        normalized: { videoPath: "", coverPath: "", title: "", body: "", hashtags: "", saveDraft: false },
      };
    }
    if (!videoPath) {
      return { ok: false, error_code: "MISSING_REQUIRED_PARAM", error: "缺少必填参数 videoPath" };
    }
    if (!title) {
      return { ok: false, error_code: "MISSING_REQUIRED_PARAM", error: "缺少必填参数 title（1-20字）" };
    }
    if (!body) {
      return { ok: false, error_code: "MISSING_REQUIRED_PARAM", error: "缺少必填参数 body" };
    }
    const titleLen = charLength(title);
    if (titleLen < 1 || titleLen > 20) {
      return {
        ok: false,
        error_code: "INVALID_TITLE_LENGTH",
        error: `小红书标题需为 1-20 字，当前为 ${titleLen} 字`,
      };
    }

    const hygiene = checkCopyHygiene({ title, body, hashtags });
    if (!hygiene.ok) {
      return {
        ok: false,
        error_code: "COPY_HYGIENE_BLOCKED",
        error: `文案含内部工程/禁用词: ${hygiene.violations.map((v) => `${v.field}:${v.rule}`).join(", ")}`,
        violations: hygiene.violations,
      };
    }

    const videoProbe = probeVideoFile(videoPath);
    if (!videoProbe.ok) {
      return { ok: false, error_code: videoProbe.errorCode, error: videoProbe.error };
    }
    warnings.push(...(videoProbe.warnings || []));

    let resolvedCoverPath = "";
    if (coverPath) {
      const coverCheck = validateImageFiles([coverPath]);
      if (!coverCheck.ok) {
        return { ok: false, error_code: coverCheck.errorCode, error: coverCheck.error };
      }
      resolvedCoverPath = coverCheck.files[0].path;
    }

    const fullBody = [body, hashtags].filter(Boolean).join("\n\n");
    const copyAuditRes = runXhsCliJson([
      "validate-copy",
      "--title",
      title,
      "--body",
      fullBody,
      "--files",
      videoProbe.path,
    ]);
    if (!copyAuditRes.available) {
      return { ok: false, error_code: copyAuditRes.error_code, error: copyAuditRes.error };
    }
    const copyAudit = copyAuditRes.data || {};
    if (!copyAuditRes.ok || copyAudit.status !== "ok" || (Array.isArray(copyAudit.errors) && copyAudit.errors.length > 0)) {
      return {
        ok: false,
        error_code: "XHS_COPY_AUDIT_FAILED",
        error: `xhs-publisher 文案/媒体审计未通过: ${JSON.stringify(copyAudit.errors || copyAuditRes.stderr || copyAuditRes.stdout)}`,
        copyAudit,
      };
    }

    const rateRes = runXhsCliJson(["rate-status"]);
    const rateStatus = rateRes.data || {};
    if (mode === "live" && (!rateStatus.can_publish_now || rateStatus.in_quiet_hours)) {
      return {
        ok: false,
        error_code: "XHS_RATE_OR_QUIET_GATE",
        error: `当前受小红书发稿频控或夜间静默门禁拦截（in_quiet_hours=${rateStatus.in_quiet_hours}, can_publish_now=${rateStatus.can_publish_now}）`,
        rateStatus,
      };
    }

    return {
      ok: true,
      templateOnly: false,
      warnings,
      mediaInfo: videoProbe.mediaInfo,
      coverChecked: Boolean(resolvedCoverPath),
      copyAudit,
      rateStatus,
      normalized: {
        videoPath: videoProbe.path,
        coverPath: resolvedCoverPath,
        title,
        body,
        hashtags,
        fullBody,
        saveDraft,
      },
    };
  }

  // publish-images
  const imagePaths = parseImagePaths(payload.imagePaths);
  const hasAny = Boolean(imagePaths.length || title || body || hashtags);
  if (mode === "shadow" && !hasAny) {
    return {
      ok: true,
      templateOnly: true,
      warnings: ["未传入实参，已完成小红书图文发布模板与本地工具链影子预检。"],
      normalized: { imagePaths: [], title: "", body: "", hashtags: "", saveDraft: false },
    };
  }
  if (!imagePaths.length) {
    return { ok: false, error_code: "MISSING_REQUIRED_PARAM", error: "缺少必填参数 imagePaths" };
  }
  if (!title) {
    return { ok: false, error_code: "MISSING_REQUIRED_PARAM", error: "缺少必填参数 title（1-20字）" };
  }
  if (!body) {
    return { ok: false, error_code: "MISSING_REQUIRED_PARAM", error: "缺少必填参数 body" };
  }
  const titleLen = charLength(title);
  if (titleLen < 1 || titleLen > 20) {
    return {
      ok: false,
      error_code: "INVALID_TITLE_LENGTH",
      error: `小红书标题需为 1-20 字，当前为 ${titleLen} 字`,
    };
  }

  const hygiene = checkCopyHygiene({ title, body, hashtags });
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
  const resolvedImages = imgCheck.files.map((f) => f.path);
  const fullBody = [body, hashtags].filter(Boolean).join("\n\n");
  const copyAuditRes = runXhsCliJson([
    "validate-copy",
    "--title",
    title,
    "--body",
    fullBody,
    "--files",
    ...resolvedImages,
  ]);
  if (!copyAuditRes.available) {
    return { ok: false, error_code: copyAuditRes.error_code, error: copyAuditRes.error };
  }
  const copyAudit = copyAuditRes.data || {};
  if (!copyAuditRes.ok || copyAudit.status !== "ok" || (Array.isArray(copyAudit.errors) && copyAudit.errors.length > 0)) {
    return {
      ok: false,
      error_code: "XHS_COPY_AUDIT_FAILED",
      error: `xhs-publisher 文案/图片审计未通过: ${JSON.stringify(copyAudit.errors || copyAuditRes.stderr || copyAuditRes.stdout)}`,
      copyAudit,
    };
  }

  const rateRes = runXhsCliJson(["rate-status"]);
  const rateStatus = rateRes.data || {};
  if (mode === "live" && (!rateStatus.can_publish_now || rateStatus.in_quiet_hours)) {
    return {
      ok: false,
      error_code: "XHS_RATE_OR_QUIET_GATE",
      error: `当前受小红书发稿频控或夜间静默门禁拦截（in_quiet_hours=${rateStatus.in_quiet_hours}, can_publish_now=${rateStatus.can_publish_now}）`,
      rateStatus,
    };
  }

  return {
    ok: true,
    templateOnly: false,
    warnings,
    imageCount: resolvedImages.length,
    copyAudit,
    rateStatus,
    normalized: {
      imagePaths: resolvedImages,
      title,
      body,
      hashtags,
      fullBody,
      saveDraft,
    },
  };
}

function buildXhsEgoScript(command, mode, normalized, screenshotPath) {
  const targetUrl =
    command === "publish-images"
      ? "https://creator.xiaohongshu.com/publish/publish?from=homepage&target=image"
      : "https://creator.xiaohongshu.com/publish/publish?from=homepage&target=video";

  const cfg = {
    spaceName: "wechatbot-xhs-publisher",
    command,
    mode,
    targetUrl,
    screenshotPath,
    payload: normalized,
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

async function detectAuthGate(page) {
  const info = await page.evaluate(() => {
    const text = (document.body?.innerText || "").slice(0, 4000);
    const url = location.href;
    const hasQr = Boolean(
      document.querySelector('.login-container, .qrcode-img, img[src*="qrcode"], canvas.qrcode, .login-qrcode, [class*="login-box"]')
    );
    const hasCaptcha = Boolean(
      document.querySelector('[class*="captcha"], iframe[src*="captcha"], [class*="slider-verify"], .reds-captcha, #tcaptcha_transform_dy')
    );
    const loginWords = ["扫码登录", "验证码登录", "手机号登录", "安全验证", "请完成验证", "向右滑动"];
    const matchedWord = loginWords.find((w) => text.includes(w)) || "";
    const isLoginUrl = /\\/login|passport/i.test(url);
    return { url, hasQr, hasCaptcha, matchedWord, isLoginUrl };
  });
  return Boolean(info.isLoginUrl || info.hasQr || info.hasCaptcha || info.matchedWord) ? info : null;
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
      // try next selector
    }
  }
  return "";
}

async function clickFirstVisible(page, selectors, timeoutEach = 2200) {
  for (const sel of selectors) {
    try {
      await page.click(sel, { timeout: timeoutEach });
      return sel;
    } catch {
      // try next selector
    }
  }
  return "";
}

const { task, page } = await openSpace();
try {
  await page.goto(CFG.targetUrl, { waitUntil: "domcontentloaded", timeout: 30000 });
  await page.waitForTimeout(2600);

  const gate = await detectAuthGate(page);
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
      message: "检测到小红书登录二维码或安全验证门禁，已移交 Ego Lite 浏览器控制权（绝不绕过验证），请人工完成后重试。"
    }));
  } else {
    const details = { targetUrl: CFG.targetUrl, actions: [] };

    if (CFG.command === "publish-video") {
      try {
        await page.setInputFiles("input.upload-input", [CFG.payload.videoPath]);
        details.actions.push("upload:setInputFiles:input.upload-input");
      } catch {
        await page.setInputFiles('input[type="file"]', [CFG.payload.videoPath]);
        details.actions.push("upload:setInputFiles:input[type=file]");
      }
      await page.waitForSelector('input[placeholder*="填写标题"], input[placeholder*="标题"], .tiptap, [contenteditable="true"]', {
        state: "visible",
        timeout: 45000,
      });
      await page.waitForTimeout(2500);
      details.actions.push("editor:visible");
    } else {
      const switched = await clickFirstVisible(page, ['text="上传图文"'], 3000);
      details.actions.push("switch_tab:" + (switched || "already_or_skipped"));
      await page.waitForTimeout(1000);
      try {
        await page.setInputFiles("input.upload-input", CFG.payload.imagePaths);
        details.actions.push("upload:setInputFiles:input.upload-input");
      } catch {
        await page.setInputFiles('input[type="file"]', CFG.payload.imagePaths);
        details.actions.push("upload:setInputFiles:input[type=file]");
      }
      await page.waitForSelector('input[placeholder*="填写标题"], input[placeholder*="标题"], .tiptap, [contenteditable="true"]', {
        state: "visible",
        timeout: 35000,
      });
      await page.waitForTimeout(2000);
      details.actions.push("editor:visible");
    }

    const titleSel = await fillBySelectors(page, [
      'input[placeholder*="填写标题"]',
      'input[placeholder*="标题会有更多赞"]',
      'input[placeholder*="标题"]',
      '.titleInput input',
    ], CFG.payload.title);
    details.actions.push("title:" + (titleSel || "not_found"));

    const bodySel = await fillBySelectors(page, [
      '.tiptap.ProseMirror[contenteditable="true"]',
      '#post-textarea',
      '[data-placeholder*="输入正文"]',
      '.ql-editor[contenteditable="true"]',
      'div[contenteditable="true"]',
      'textarea',
    ], CFG.payload.fullBody);
    details.actions.push("body:" + (bodySel || "not_found"));

    if (CFG.command === "publish-video" && CFG.payload.coverPath) {
      await page.waitForTimeout(1500);
      const coverTrigger = await clickFirstVisible(page, [
        'text="修改封面"',
        'text="设置封面"',
        'text="更换封面"',
        '.cover-btn',
        '[class*="cover"] button',
      ], 3000);
      details.actions.push("cover_trigger:" + (coverTrigger || "not_found"));
      if (coverTrigger) {
        await page.waitForTimeout(1400);
        const uploadTab = await clickFirstVisible(page, [
          'text="上传封面"',
          'text="本地上传"',
          'text="自定义封面"',
        ], 2500);
        details.actions.push("cover_tab:" + (uploadTab || "none"));
        await page.waitForTimeout(700);

        let coverUploaded = "";
        for (const imgSel of [
          'input[type="file"][accept*="image"]',
          '.d-modal input[type="file"]',
          '[role="dialog"] input[type="file"]',
        ]) {
          try {
            await page.setInputFiles(imgSel, [CFG.payload.coverPath]);
            coverUploaded = "setInputFiles:" + imgSel;
            break;
          } catch {
            // try next
          }
        }
        if (!coverUploaded) {
          for (const pickSel of ['text="上传图片"', 'text="选择图片"', 'text="点击上传"']) {
            try {
              const chooserPromise = page.waitForFileChooser({ timeout: 5000 });
              await page.click(pickSel, { timeout: 2200 });
              const chooser = await chooserPromise;
              await chooser.setFiles([CFG.payload.coverPath]);
              coverUploaded = "fileChooser:" + pickSel;
              break;
            } catch {
              // try next
            }
          }
        }
        details.actions.push("cover_upload:" + (coverUploaded || "not_found"));
        await page.waitForTimeout(2200);

        const coverConfirm = await clickFirstVisible(page, [
          '[role="dialog"] button:has-text("确定")',
          '.d-modal button:has-text("确定")',
          'button:has-text("确定")',
          'button:has-text("完成")',
        ], 3000);
        details.actions.push("cover_confirm:" + (coverConfirm || "not_found"));
        await page.waitForTimeout(1500);
      }
    }

    const domCheck = await page.evaluate(() => {
      const titleInput = document.querySelector('input[placeholder*="填写标题"], input[placeholder*="标题"]');
      const editor = document.querySelector('.tiptap.ProseMirror[contenteditable="true"], #post-textarea, .ql-editor[contenteditable="true"], div[contenteditable="true"], textarea');
      const bodyText = (document.body?.innerText || "").slice(0, 1200);
      return {
        observedTitle: titleInput ? (titleInput.value || "") : "",
        observedBodyLen: editor ? ((editor.innerText || editor.value || "").trim().length) : 0,
        hasPublishButton: /发布/.test(bodyText),
        hasSaveDraftButton: /暂存离开/.test(bodyText),
      };
    });
    details.domCheck = domCheck;

    let published = false;
    let savedDraft = false;
    if (CFG.mode === "live") {
      const pubSel = await clickFirstVisible(page, [
        'button.publishBtn',
        'button:has-text("发布")',
      ], 4000);
      if (pubSel) {
        published = true;
        details.actions.push("submitted:" + pubSel);
        await page.waitForTimeout(3000);
      }
    } else if (CFG.payload.saveDraft) {
      const draftSel = await clickFirstVisible(page, [
        'button:has-text("暂存离开")',
        'text="暂存离开"',
      ], 3000);
      if (draftSel) {
        savedDraft = true;
        details.actions.push("saved_draft:" + draftSel);
        await page.waitForTimeout(2000);
      }
    }

    await page.screenshot({ path: CFG.screenshotPath });
    const finalUrl = await page.url();
    const keepPages = (CFG.mode === "prepublish" && !savedDraft) ? ["p1"] : [];
    await task.finish({ keep: keepPages });

    console.log(JSON.stringify({
      ok: true,
      mode: CFG.mode,
      command: CFG.command,
      published,
      savedDraft,
      prepublishStoppedBeforeSubmit: CFG.mode === "prepublish",
      url: finalUrl,
      screenshotPath: CFG.screenshotPath,
      details
    }));
  }
} catch (err) {
  try {
    await page.screenshot({ path: CFG.screenshotPath });
  } catch {}
  console.log(JSON.stringify({
    ok: false,
    error_code: "XHS_BROWSER_ERROR",
    mode: CFG.mode,
    command: CFG.command,
    screenshotPath: CFG.screenshotPath,
    error: err && err.message ? err.message : String(err)
  }));
}
`;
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
      error: `不支持的 command: ${args.command}（支持: publish-video | publish-images）`,
    });
    return;
  }

  const check = validateXhsPayload(args.command, args.mode, args.payload);
  if (!check.ok) {
    emitJsonAndExit({
      ok: false,
      mode: args.mode,
      command: args.command,
      error_code: check.error_code,
      error: check.error,
      violations: check.violations || undefined,
      copyAudit: check.copyAudit || undefined,
      rateStatus: check.rateStatus || undefined,
    });
    return;
  }

  const egoAvailable = fs.existsSync(EGO_BROWSER_BIN);
  const xhsCliAvailable = fs.existsSync(XHS_PUBLISHER_BIN);
  if (args.mode === "shadow") {
    emitJsonAndExit({
      ok: true,
      mode: "shadow",
      runner: "xhs_runner",
      command: args.command,
      channelBackend: "ego_browser",
      targetSite: "creator.xiaohongshu.com",
      templateOnly: Boolean(check.templateOnly),
      egoBrowserAvailable: egoAvailable,
      xhsCliAvailable,
      ffprobeBinary: FFPROBE_BIN,
      copyHygienePassed: true,
      copyAudit: check.copyAudit || undefined,
      rateStatus: check.rateStatus || undefined,
      mediaInfo: check.mediaInfo || undefined,
      imageCount: check.imageCount || undefined,
      coverChecked: Boolean(check.coverChecked),
      normalized: check.normalized,
      warnings: check.warnings || [],
      previewSummary: `shadow 预检通过：xhs_runner.${args.command}（未启动浏览器）`,
    });
    return;
  }

  const screenshotPath = makeScreenshotPath(`xhs-${args.command}-${args.mode}`);
  const script = buildXhsEgoScript(args.command, args.mode, check.normalized, screenshotPath);
  const res = runEgoBrowserScript(script, 180000);
  emitJsonAndExit({
    ...res,
    runner: "xhs_runner",
    command: args.command,
    mode: args.mode,
    copyAudit: check.copyAudit || undefined,
    rateStatus: check.rateStatus || undefined,
    warnings: check.warnings || [],
  });
}

main();
