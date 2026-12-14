export type CollectorPlatform = "ably" | "4910" | "zigzag" | "domeggook";
export type CollectorSettings = {
  url: string;
  keyword: string;
  limit: number;
  headless: boolean;
  autoCategory: boolean;
  emptyRounds: number;
  thumbnails: boolean;
  spreadsheetId: string;
  worksheet: string;
  ablyTop10?: boolean;
  kr4910Top20?: boolean;
};

const sheetsOnlyPatch = 5;
const ablyRankedPatch = 6;
export const SHEETS_ONLY_AGENT_VERSION = `0.5.${sheetsOnlyPatch}`;
export const ABLY_RANKED_AGENT_VERSION = `0.5.${ablyRankedPatch}`;

// Keep the same compatibility rules in the admin, job creation and SQL dispatch.
const agentVersionPattern = (patch: number) =>
  `^(0[.](5[.]([${patch}-9]|[1-9][0-9]+)|([6-9]|[1-9][0-9]+)[.][0-9]+)|[1-9][0-9]*[.][0-9]+[.][0-9]+)$`;
export const SHEETS_ONLY_AGENT_PATTERN = agentVersionPattern(sheetsOnlyPatch);
export const ABLY_RANKED_AGENT_PATTERN = agentVersionPattern(ablyRankedPatch);
export const KR4910_PATTERN = agentVersionPattern(7);
export const supports4910Ranked = (version: unknown) => typeof version === "string" && new RegExp(KR4910_PATTERN).test(version);
const sheetsOnlyAgentVersion = new RegExp(SHEETS_ONLY_AGENT_PATTERN);
const rankedAgentVersion = new RegExp(ABLY_RANKED_AGENT_PATTERN);

export function supportsSheetsOnlyCollection(value: unknown): boolean {
  return typeof value === "string" && sheetsOnlyAgentVersion.test(value);
}

export function supportsAblyRankedCollection(value: unknown): boolean {
  return typeof value === "string" && rankedAgentVersion.test(value);
}

export function defaultCollectorSettings(platform: CollectorPlatform): CollectorSettings {
  return { url: platform === "zigzag" ? "https://zigzag.kr/" : "", keyword: "",
    limit: 100, headless: true, autoCategory: true, emptyRounds: 5,
    thumbnails: false, spreadsheetId: "", worksheet: "",
    ...(platform === "ably" ? { ablyTop10: false } : {}) };
}

const hosts: Record<CollectorPlatform, string[]> = {
  ably: ["a-bly.com"], "4910": ["4910.kr"], zigzag: ["zigzag.kr"], domeggook: ["domeggook.com"],
};

// Shared by the admin form and API. No arbitrary PC paths, credentials or commands.
export function validateCollectorSettings(platform: CollectorPlatform, input: unknown): CollectorSettings {
  if (!input || typeof input !== "object" || Array.isArray(input)) throw new Error("invalid_settings");
  const value = input as Record<string, unknown>;
  const settings = defaultCollectorSettings(platform);
  if (platform === "4910" && value.kr4910Top20 !== undefined) {
    if (typeof value.kr4910Top20 !== "boolean") throw new Error("invalid_settings");
    settings.kr4910Top20 = value.kr4910Top20;
  }
  if (platform === "ably") {
    if (value.ablyTop10 !== undefined && typeof value.ablyTop10 !== "boolean") throw new Error("invalid_settings");
    settings.ablyTop10 = value.ablyTop10 === true;
  }
  for (const key of ["url", "keyword", "spreadsheetId", "worksheet"] as const) {
    if (typeof value[key] !== "string") throw new Error("invalid_settings");
    settings[key] = value[key].trim();
  }
  if (settings.url.length > 2000 || settings.keyword.length > 500 || settings.worksheet.length > 100 ||
      /[\u0000-\u001f]/.test(settings.keyword + settings.worksheet)) throw new Error("invalid_settings");
  if (settings.url) {
    let url: URL;
    try { url = new URL(settings.url); } catch { throw new Error("invalid_collector_url"); }
    if (url.protocol !== "https:" || url.username || url.password || (url.port && url.port !== "443") ||
        !hosts[platform].some((host) => url.hostname === host || url.hostname.endsWith("." + host))) {
      throw new Error("invalid_collector_url");
    }
  }
  if (platform === "domeggook" && settings.url) throw new Error("keyword_required");
  if (!settings.url && ((platform === "ably" && !settings.ablyTop10) || platform === "zigzag")) {
    throw new Error("url_required");
  }
  if (platform === "domeggook" && !settings.keyword) throw new Error("keyword_required");
  for (const key of ["headless", "autoCategory", "thumbnails"] as const) {
    if (typeof value[key] !== "boolean") throw new Error("invalid_settings");
    settings[key] = value[key];
  }
  for (const key of ["limit", "emptyRounds"] as const) {
    const number = value[key];
    if (typeof number !== "number" || !Number.isInteger(number) || number < 1 || number > (key === "limit" ? 10000 : 100)) {
      throw new Error("invalid_settings");
    }
    settings[key] = number;
  }
  if (platform === "4910" && !settings.url && !settings.keyword && !settings.autoCategory && !settings.kr4910Top20) throw new Error("url_required");
  if (settings.spreadsheetId && !/^[A-Za-z0-9_-]{20,200}$/.test(settings.spreadsheetId)) throw new Error("invalid_spreadsheet_id");
  return settings;
}
