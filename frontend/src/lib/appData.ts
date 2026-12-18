const APP_DATA_PLATFORM_VERSION = 15;

export function supportsAppData(installedVersion: number | null | undefined): boolean {
  return (installedVersion ?? 0) >= APP_DATA_PLATFORM_VERSION;
}
