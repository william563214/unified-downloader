import type { AppSettings, SiteId } from "./settings";

export const site_dir_labels: Record<SiteId, string> = {
  gofile: "Gofile",
  bunkr: "Bunkr",
  filester: "Filester",
  iwara: "Iwara",
  bilibili: "Bilibili",
  mega: "MEGA",
  gallerydl: "gallery-dl",
  ytdlp: "yt-dlp",
  direct: "直連",
};

type DirSettings = Pick<AppSettings, "downloadDir" | "siteDirs">;

/** the source's own folder, else the default one */
export function outputDirFor(settings: DirSettings, site?: string | null): string {
  return settings.siteDirs?.[site as SiteId]?.trim() || settings.downloadDir;
}

/** every configured folder once, default first */
export function allOutputDirs(settings: DirSettings): string[] {
  const dirs = [settings.downloadDir, ...Object.values(settings.siteDirs ?? {})];
  return [...new Set(dirs.map((dir) => dir?.trim()).filter(Boolean))];
}

/** a URL alone cannot tell these three apart; only the core's resolver can */
export function needsResolve(settings: DirSettings, site: string): boolean {
  return (
    site === "direct" &&
    Boolean(
      settings.siteDirs?.direct ||
        settings.siteDirs?.gallerydl ||
        settings.siteDirs?.ytdlp,
    )
  );
}
