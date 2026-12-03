import fs from "node:fs";
import path from "node:path";
import {
  EGO_BROWSER_BIN,
  FFPROBE_BIN,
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

const SUPPORTED_COMMANDS = new Set(["publish-video", "publish-images", "post-comment"]);

function charLength(str) {
  return Array.from(String(str || "").trim()).length;
}

function validateChannelsPayload(command, mode, payload) {
  const warnings = [];
  if (command === "publish-video") {
    const videoPath = String(payload.videoPath || "").trim();
    const shortTitle = String(payload.shortTitle || "").trim();
    const description = String(payload.description || "").trim();
    const hashtags = String(payload.hashtags || "").trim();
    const hasAny = Boolean(videoPath || shortTitle || description || hashtags);

    if (mode === "shadow" && !hasAny) {
      return {
        ok: true,
        templateOnly: true,
        warnings: ["未传入实参，已完成视频号短视频发布模板与本地工具链影子预检。"],
        normalized: { videoPath: "", shortTitle: "", description: "", hashtags: "" },
      };
    }
    if (!videoPath) {
      return { ok: false, error_code: "MISSING_REQUIRED_PARAM", error: "缺少必填参数 videoPath" };
    }
    if (!shortTitle) {
      return { ok: false, error_code: "MISSING_REQUIRED_PARAM", error: "缺少必填参数 shortTitle（6-16字）" };
    }
    const titleLen = charLength(shortTitle);
    if (titleLen < 6 || titleLen > 16) {
      return {
        ok: false,
        error_code: "INVALID_SHORT_TITLE",
        error: `视频号短标题长度需为 6-16 字，当前为 ${titleLen} 字: "${shortTitle}"`,
      };
    }
    const hygiene = checkCopyHygiene({ shortTitle, description, hashtags });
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
    return {
      ok: true,
      templateOnly: false,
      warnings,
      mediaInfo: videoProbe.mediaInfo,
      normalized: {
        videoPath: videoProbe.path,
        shortTitle,
        description,
        hashtags,
      },
    };
  }

  if (command === "publish-images") {
    const imagePaths = parseImagePaths(payload.imagePaths);
    const shortTitle = String(payload.shortTitle || "").trim();
    const description = String(payload.description || "").trim();
    const hashtags = String(payload.hashtags || "").trim();
    const hasAny = Boolean(imagePaths.length || shortTitle || description || hashtags);

    if (mode === "shadow" && !hasAny) {
      return {
        ok: true,
        templateOnly: true,
        warnings: ["未传入实参，已完成视频号图文发布模板与本地工具链影子预检。"],
        normalized: { imagePaths: [], shortTitle: "", description: "", hashtags: "" },
      };
    }
    if (!imagePaths.length) {
      return { ok: false, error_code: "MISSING_REQUIRED_PARAM", error: "缺少必填参数 imagePaths" };
    }
    if (!shortTitle) {
      return { ok: false, error_code: "MISSING_REQUIRED_PARAM", error: "缺少必填参数 shortTitle（6-16字）" };
    }
    const titleLen = charLength(shortTitle);
    if (titleLen < 6 || titleLen > 16) {
      return {
        ok: false,
        error_code: "INVALID_SHORT_TITLE",
        error: `视频号短标题长度需为 6-16 字，当前为 ${titleLen} 字: "${shortTitle}"`,
      };
    }
    const hygiene = checkCopyHygiene({ shortTitle, description, hashtags });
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
        shortTitle,
        description,
        hashtags,
      },
    };
  }

  // post-comment
  const videoTitleKeyword = String(payload.videoTitleKeyword || "").trim();
  const commentText = String(payload.commentText || "").trim();
  const hasAny = Boolean(videoTitleKeyword || commentText);

  if (mode === "shadow" && !hasAny) {
    return {
      ok: true,
      templateOnly: true,
      warnings: ["未传入实参，已完成视频号评论发布模板与文案拦截影子预检。"],
      normalized: { videoTitleKeyword: "", commentText: "" },
    };
  }
  if (!videoTitleKeyword) {
    return { ok: false, error_code: "MISSING_REQUIRED_PARAM", error: "缺少必填参数 videoTitleKeyword" };
  }
  if (!commentText) {
    return { ok: false, error_code: "MISSING_REQUIRED_PARAM", error: "缺少必填参数 commentText" };
  }
  const hygiene = checkCopyHygiene({ videoTitleKeyword, commentText });
  if (!hygiene.ok) {
    return {
      ok: false,
      error_code: "COPY_HYGIENE_BLOCKED",
      error: `评论内容含内部工程/禁用词: ${hygiene.violations.map((v) => `${v.field}:${v.rule}`).join(", ")}`,
      violations: hygiene.violations,
    };
  }
  return {
    ok: true,
    templateOnly: false,
    warnings,
    normalized: { videoTitleKeyword, commentText },
  };
}

function buildChannelsEgoScript(command, mode, normalized, screenshotPath) {
  const targetUrl =
    command === "post-comment"
      ? "https://channels.weixin.qq.com/platform/comment"
      : "https://channels.weixin.qq.com/platform/post/create";

  const cfg = {
    spaceName: "wechatbot-channels-publisher",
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
      document.querySelector('img[src*="qrcode"], canvas.qrcode, .login-qrcode, .qrcode-wrap')
    );
    const hasCaptcha = Boolean(
      document.querySelector('#tcaptcha_transform_dy, iframe[src*="captcha"], .verify-wrap, .slider-verify')
    );
    const loginWords = ["微信扫码登录", "请使用微信扫描二维码", "扫码登录", "安全验证", "请完成验证"];
    const matchedWord = loginWords.find((w) => text.includes(w)) || "";
    return { url, hasQr, hasCaptcha, matchedWord, isLoginUrl: url.includes("/login") };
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

async function uploadFiles(page, files, triggerSelectors) {
  try {
    await page.setInputFiles("input[type=file]", files);
    return "setInputFiles:input[type=file]";
  } catch {
    for (const sel of triggerSelectors) {
      try {
        const chooserPromise = page.waitForFileChooser({ timeout: 6000 });
        await page.click(sel, { timeout: 2500 });
        const chooser = await chooserPromise;
        await chooser.setFiles(files);
        return "fileChooser:" + sel;
      } catch {
        // try next trigger
      }
    }
  }
  throw new Error("未找到可用的文件上传控件（input[type=file] 或上传按钮）");
}

const { task, page } = await openSpace();
try {
  await page.goto(CFG.targetUrl, { waitUntil: "domcontentloaded", timeout: 30000 });
  await page.waitForTimeout(2500);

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
      message: "检测到视频号登录二维码或安全验证门禁，已移交 Ego Lite 浏览器控制权（绝不绕过验证），请人工扫码后重试。"
    }));
  } else {
    const details = { targetUrl: CFG.targetUrl, actions: [] };

    if (CFG.command === "publish-video") {
      const uploadWay = await uploadFiles(page, [CFG.payload.videoPath], [
        'text="上传视频"',
        ".upload-content",
        ".post-upload-wrap",
      ]);
      details.actions.push(uploadWay);
      await page.waitForTimeout(3000);

      const fullDesc = [CFG.payload.description, CFG.payload.hashtags].filter(Boolean).join("\\n");
      if (fullDesc) {
        const descSel = await fillBySelectors(page, [
          ".input-editor",
          '[data-placeholder*="添加描述"]',
          'div[contenteditable="true"]',
          "textarea",
        ], fullDesc);
        details.actions.push("desc:" + (descSel || "not_found"));
      }

      const titleSel = await fillBySelectors(page, [
        'input[placeholder*="短标题"]',
        'input[placeholder*="概括视频"]',
        'input[placeholder*="标题"]',
      ], CFG.payload.shortTitle);
      details.actions.push("shortTitle:" + (titleSel || "not_found"));
    } else if (CFG.command === "publish-images") {
      try {
        await page.click('text="图文"', { timeout: 3000 });
        details.actions.push("switch_tab:图文");
        await page.waitForTimeout(1000);
      } catch {
        details.actions.push("switch_tab:skipped");
      }
      const uploadWay = await uploadFiles(page, CFG.payload.imagePaths, [
        'text="上传图片"',
        ".upload-content",
        ".post-upload-wrap",
      ]);
      details.actions.push(uploadWay);
      await page.waitForTimeout(2500);

      const fullDesc = [CFG.payload.description, CFG.payload.hashtags].filter(Boolean).join("\\n");
      if (fullDesc) {
        const descSel = await fillBySelectors(page, [
          ".input-editor",
          'div[contenteditable="true"]',
          "textarea",
        ], fullDesc);
        details.actions.push("desc:" + (descSel || "not_found"));
      }
      const titleSel = await fillBySelectors(page, [
        'input[placeholder*="短标题"]',
        'input[placeholder*="标题"]',
      ], CFG.payload.shortTitle);
      details.actions.push("shortTitle:" + (titleSel || "not_found"));
    } else if (CFG.command === "post-comment") {
      const kw = CFG.payload.videoTitleKeyword;
      const foundOnCommentPage = await page.evaluate((keyword) => {
        const body = document.body?.innerText || "";
        return body.includes(keyword);
      }, kw);
      if (!foundOnCommentPage) {
        await page.goto("https://channels.weixin.qq.com/platform/post/list", {
          waitUntil: "domcontentloaded",
          timeout: 30000,
        });
        await page.waitForTimeout(2000);
      }
      try {
        await page.click(\`text=\${kw}\`, { timeout: 3500 });
        details.actions.push("matched_video:" + kw);
        await page.waitForTimeout(1500);
      } catch {
        details.actions.push("matched_video:not_clickable");
      }
      const commentSel = await fillBySelectors(page, [
        'textarea[placeholder*="评论"]',
        'textarea[placeholder*="回复"]',
        'input[placeholder*="评论"]',
        'div[contenteditable="true"]',
      ], CFG.payload.commentText);
      details.actions.push("commentBox:" + (commentSel || "not_found"));
    }

    let published = false;
    if (CFG.mode === "live") {
      const submitSelectors =
        CFG.command === "post-comment"
          ? ['button:has-text("发送")', 'button:has-text("回复")', 'button:has-text("发表")']
          : ['button:has-text("发表")', 'button:has-text("发布")'];
      for (const sel of submitSelectors) {
        try {
          await page.click(sel, { timeout: 3000 });
          published = true;
          details.actions.push("submitted:" + sel);
          await page.waitForTimeout(2000);
          break;
        } catch {
          // try next submit button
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
      published,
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
    error_code: "CHANNELS_BROWSER_ERROR",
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
      error: `不支持的 command: ${args.command}（支持: publish-video | publish-images | post-comment）`,
    });
    return;
  }

  const check = validateChannelsPayload(args.command, args.mode, args.payload);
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

  const egoAvailable = fs.existsSync(EGO_BROWSER_BIN);
  if (args.mode === "shadow") {
    emitJsonAndExit({
      ok: true,
      mode: "shadow",
      runner: "channels_runner",
      command: args.command,
      channelBackend: "ego_browser",
      targetSite: "channels.weixin.qq.com",
      templateOnly: Boolean(check.templateOnly),
      egoBrowserAvailable: egoAvailable,
      ffprobeBinary: FFPROBE_BIN,
      copyHygienePassed: true,
      mediaInfo: check.mediaInfo || undefined,
      imageCount: check.imageCount || undefined,
      normalized: check.normalized,
      warnings: check.warnings || [],
      previewSummary: `shadow 预检通过：channels_runner.${args.command}（未启动浏览器）`,
    });
    return;
  }

  const screenshotPath = makeScreenshotPath(`channels-${args.command}-${args.mode}`);
  const script = buildChannelsEgoScript(args.command, args.mode, check.normalized, screenshotPath);
  const res = runEgoBrowserScript(script);
  emitJsonAndExit({
    ...res,
    runner: "channels_runner",
    command: args.command,
    mode: args.mode,
    warnings: check.warnings || [],
  });
}

main();
