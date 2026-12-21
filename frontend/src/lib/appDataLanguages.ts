// The device bundle only ships grammars for formats commonly written as app data.
export const bundledLanguages = {
  json: () => import("@shikijs/langs/json"),
  jsonl: () => import("@shikijs/langs/jsonl"),
  toml: () => import("@shikijs/langs/toml"),
  yaml: () => import("@shikijs/langs/yaml"),
  log: () => import("@shikijs/langs/log"),
  markdown: () => import("@shikijs/langs/markdown"),
  ini: () => import("@shikijs/langs/ini"),
  csv: () => import("@shikijs/langs/csv"),
  dotenv: () => import("@shikijs/langs/dotenv"),
};
