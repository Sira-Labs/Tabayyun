// Offering a fetched file as a download (spec 038).

/** Offer a file as a download. */
export function saveFile(name: string, blob: Blob): void {
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = name;
  a.click();
  URL.revokeObjectURL(url);
}

/** The file name a `Content-Disposition: attachment; filename="…"` header gives, else `fallback`. */
export function fileNameOf(headers: Headers, fallback: string): string {
  const found = /filename="([^"\\/]+)"/.exec(headers.get("Content-Disposition") ?? "");
  return found?.[1] ?? fallback;
}
