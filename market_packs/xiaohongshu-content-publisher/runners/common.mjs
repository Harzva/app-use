import fs from "node:fs";
import path from "node:path";
import os from "node:os";
import { spawnSync } from "node:child_process";

export const REAL_HOME = fs.existsSync("/Users/mac") ? "/Users/mac" : os.homedir();
export const LOCAL_BIN = "/Users/mac/.local/bin";
export const EGO_BROWSER_BIN = "/Users/mac/.local/bin/ego-browser";
export const XHS_PUBLISHER_BIN = "/Users/mac/.local/bin/xhs-publisher";
export const MD2WECHAT_BIN = "/Users/mac/.local/bin/md2wechat";
export const FFPROBE_BIN = fs.existsSync("/Users/mac/.local/bin/ffprobe")
  ? "/Users/mac/.local/bin/ffprobe"
  : "ffprobe";

export const VALID_MODES = new Set(["shadow", "prepublish", "live"]);

export const IMAGE_EXTENSIONS = new Set([".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"]);
export const VIDEO_EXTENSIONS = new Set([".mp4", ".mov", ".m4v", ".webm", ".mkv", ".avi"]);
export const MARKDOWN_EXTENSIONS = new Set([".md", ".markdown", ".txt"]);

const BANNED_COPY_RULES = [
  { label: "Google Flow 生成", pattern: /Google\s*Flow(?:\s*生成)?/i },
  { label: "Gemini TTS", pattern: /Gemini\s*TTS/i },
  { label: "1080p", pattern: /\b1080p\b/i },
  { label: "NEW RELEASE", pattern: /\bNEW\s+RELEASE\b/i },
  { label: "测试版", pattern: /测试版/i },
  { label: "高音质真人配音", pattern: /高音质真人配音/ },
  { label: "多智能体协同调度", pattern: /多智能体协同调度/ },
  { label: "45+ 角色", pattern: /45\+\s*角色/ },
  { label: "开源皮肤生态", pattern: /开源皮肤生态/ },
  { label: "只草稿不发表", pattern: /只草稿不发表/ },
];

export function buildToolEnv(extra = {}) {
  const curPath = process.env.PATH || "/usr/bin:/bin:/usr/sbin:/sbin";
  const prefix = `${LOCAL_BIN}:/opt/homebrew/bin:/usr/local/bin`;
  const nextPath = curPath.includes(LOCAL_BIN) ? curPath : `${prefix}:${curPath}`;
  return {
    ...process.env,
    HOME: REAL_HOME,
    PATH: nextPath,
    ...extra,
  };
}

export function parseCliArgs(argv) {
  const args = { command: "", mode: "shadow", payload: {} };
  let rawPayload = "{}";
  for (let i = 0; i < argv.length; i += 1) {
    const token = argv[i];
    if (token === "--command" && i + 1 < argv.length) {
      args.command = String(argv[++i] || "").trim();
    } else if (token.startsWith("--command=")) {
      args.command = token.slice("--command=".length).trim();
    } else if (token === "--mode" && i + 1 < argv.length) {
      args.mode = String(argv[++i] || "").trim().toLowerCase();
    } else if (token.startsWith("--mode=")) {
      args.mode = token.slice("--mode=".length).trim().toLowerCase();
    } else if ((token === "--payload-json" || token === "--payload") && i + 1 < argv.length) {
      rawPayload = String(argv[++i] || "{}");
    } else if (token.startsWith("--payload-json=")) {
      rawPayload = token.slice("--payload-json=".length);
    }
  }
  if (!VALID_MODES.has(args.mode)) {
    throw Object.assign(new Error(`不支持的执行模式: ${args.mode}（仅允许 shadow | prepublish | live）`), {
      errorCode: "INVALID_MODE",
    });
  }
  try {
    const parsed = rawPayload.trim() ? JSON.parse(rawPayload) : {};
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
      throw new Error("payload-json 必须是 JSON 对象");
    }
    args.payload = parsed;
  } catch (err) {
    throw Object.assign(new Error(`无法解析 --payload-json: ${err.message}`), {
      errorCode: "INVALID_PAYLOAD_JSON",
    });
  }
  return args;
}

export function checkCopyHygiene(fields) {
  const violations = [];
  for (const [field, rawVal] of Object.entries(fields || {})) {
    const text = String(rawVal || "");
    if (!text.trim()) continue;
    for (const rule of BANNED_COPY_RULES) {
      const m = text.match(rule.pattern);
      if (m) {
        violations.push({
          field,
          rule: rule.label,
          matched: m[0],
        });
      }
    }
  }
  return {
    ok: violations.length === 0,
    violations,
  };
}

export function parseImagePaths(raw) {
  if (Array.isArray(raw)) {
    return raw.map((x) => String(x || "").trim()).filter(Boolean);
  }
  const text = String(raw || "").trim();
  if (!text) return [];
  if (text.startsWith("[")) {
    try {
      const arr = JSON.parse(text);
      if (Array.isArray(arr)) {
        return arr.map((x) => String(x || "").trim()).filter(Boolean);
      }
    } catch {
      // fall through to delimiter split
    }
  }
  return text
    .split(/[\n,;]+/)
    .map((s) => s.trim().replace(/^["']|["']$/g, ""))
    .filter(Boolean);
}

export function validateImageFiles(imagePaths) {
  const resolved = [];
  for (const p of imagePaths) {
    const absPath = path.resolve(p);
    if (!fs.existsSync(absPath)) {
      return { ok: false, errorCode: "FILE_NOT_FOUND", error: `图片文件不存在: ${absPath}` };
    }
    const stat = fs.statSync(absPath);
    if (!stat.isFile() || stat.size <= 0) {
      return { ok: false, errorCode: "INVALID_FILE", error: `图片文件无效或为空: ${absPath}` };
    }
    const ext = path.extname(absPath).toLowerCase();
    if (!IMAGE_EXTENSIONS.has(ext)) {
      return {
        ok: false,
        errorCode: "UNSUPPORTED_IMAGE_FORMAT",
        error: `不支持的图片格式 ${ext || "(无后缀)"}: ${absPath}`,
      };
    }
    resolved.push({ path: absPath, sizeBytes: stat.size, ext });
  }
  return { ok: true, files: resolved };
}

export function probeVideoFile(videoPath) {
  const absPath = path.resolve(videoPath);
  if (!fs.existsSync(absPath)) {
    return { ok: false, errorCode: "FILE_NOT_FOUND", error: `视频文件不存在: ${absPath}` };
  }
  const stat = fs.statSync(absPath);
  if (!stat.isFile() || stat.size <= 0) {
    return { ok: false, errorCode: "INVALID_FILE", error: `视频文件无效或为空: ${absPath}` };
  }
  const ext = path.extname(absPath).toLowerCase();
  if (!VIDEO_EXTENSIONS.has(ext)) {
    return {
      ok: false,
      errorCode: "UNSUPPORTED_VIDEO_FORMAT",
      error: `不支持的视频格式 ${ext || "(无后缀)"}: ${absPath}`,
    };
  }
  const ff = spawnSync(
    FFPROBE_BIN,
    [
      "-v",
      "error",
      "-show_entries",
      "format=duration,size,format_name",
      "-show_entries",
      "stream=codec_type,codec_name,width,height,r_frame_rate,channels,sample_rate",
      "-of",
      "json",
      absPath,
    ],
    { encoding: "utf-8", env: buildToolEnv(), timeout: 15000 }
  );
  if (ff.error) {
    return {
      ok: true,
      path: absPath,
      sizeBytes: stat.size,
      ext,
      ffprobeAvailable: false,
      mediaInfo: null,
      warnings: [`ffprobe 不可用 (${ff.error.message})，仅完成基础文件大小校验`],
    };
  }
  if (ff.status !== 0) {
    return {
      ok: false,
      errorCode: "INVALID_VIDEO_MEDIA",
      error: `ffprobe 解析视频失败: ${(ff.stderr || ff.stdout || "").trim() || `exit ${ff.status}`}`,
    };
  }
  let parsed = {};
  try {
    parsed = JSON.parse(ff.stdout || "{}");
  } catch (err) {
    return { ok: false, errorCode: "FFPROBE_PARSE_ERROR", error: `ffprobe 输出解析失败: ${err.message}` };
  }
  const streams = Array.isArray(parsed.streams) ? parsed.streams : [];
  const videoStream = streams.find((s) => s.codec_type === "video");
  const audioStreams = streams.filter((s) => s.codec_type === "audio");
  if (!videoStream) {
    return { ok: false, errorCode: "NO_VIDEO_STREAM", error: `文件中未检测到有效视频轨: ${absPath}` };
  }
  const durationSec = Number(parsed.format?.duration || 0);
  const warnings = [];
  if (audioStreams.length > 1) {
    warnings.push(`检测到 ${audioStreams.length} 条音轨，建议压制为单轨 AAC 后发布。`);
  }
  return {
    ok: true,
    path: absPath,
    sizeBytes: stat.size,
    ext,
    ffprobeAvailable: true,
    mediaInfo: {
      durationSec: Number.isFinite(durationSec) ? Number(durationSec.toFixed(2)) : 0,
      width: videoStream.width || 0,
      height: videoStream.height || 0,
      videoCodec: videoStream.codec_name || "",
      audioStreams: audioStreams.length,
      audioCodec: audioStreams[0]?.codec_name || "",
      audioSampleRate: audioStreams[0]?.sample_rate || "",
      audioChannels: audioStreams[0]?.channels || 0,
    },
    warnings,
  };
}

export function ensurePluginRunsDir() {
  const preferred = fs.existsSync("/Volumes/SanDisk")
    ? "/Volumes/SanDisk/Builds/WeChatBot/plugin-runs"
    : path.join(os.tmpdir(), "wechatbot-plugin-runs");
  fs.mkdirSync(preferred, { recursive: true });
  return preferred;
}

export function makeScreenshotPath(prefix) {
  const dir = ensurePluginRunsDir();
  const ts = new Date().toISOString().replace(/[:.]/g, "-");
  return path.join(dir, `${prefix}-${ts}.png`);
}

export function parseLastJsonLine(stdout, stderr = "") {
  const lines = `${stdout || ""}\n${stderr || ""}`
    .split(/\r?\n/)
    .map((l) => l.trim())
    .filter(Boolean);
  for (let i = lines.length - 1; i >= 0; i -= 1) {
    const line = lines[i];
    if (line.startsWith("{") && line.endsWith("}")) {
      try {
        return JSON.parse(line);
      } catch {
        // continue scanning
      }
    }
  }
  return null;
}

export function runEgoBrowserScript(scriptSource, timeoutMs = 150000) {
  if (!fs.existsSync(EGO_BROWSER_BIN)) {
    return {
      ok: false,
      error_code: "EGO_BROWSER_NOT_FOUND",
      error: `未找到 ego-browser CLI: ${EGO_BROWSER_BIN}`,
    };
  }
  const proc = spawnSync(EGO_BROWSER_BIN, ["nodejs"], {
    input: scriptSource,
    encoding: "utf-8",
    env: buildToolEnv(),
    timeout: timeoutMs,
    maxBuffer: 10 * 1024 * 1024,
  });
  if (proc.error) {
    return {
      ok: false,
      error_code: proc.error.code === "ETIMEDOUT" ? "EGO_BROWSER_TIMEOUT" : "EGO_BROWSER_SPAWN_ERROR",
      error: proc.error.message,
    };
  }
  const parsed = parseLastJsonLine(proc.stdout || "", proc.stderr || "");
  if (parsed && typeof parsed === "object") {
    return parsed;
  }
  return {
    ok: false,
    error_code: "EGO_BROWSER_UNEXPECTED_OUTPUT",
    returncode: proc.status,
    error: (proc.stderr || proc.stdout || "ego-browser 未返回 JSON 结果").trim().slice(0, 600),
  };
}

export function emitJsonAndExit(result) {
  const payload = result && typeof result === "object" ? result : { ok: false, error: "empty result" };
  process.stdout.write(`${JSON.stringify(payload)}\n`);
  process.exit(payload.ok ? 0 : 1);
}
