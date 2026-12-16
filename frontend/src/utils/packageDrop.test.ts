import { describe, expect, it } from "vitest";

import { isPackageNoise, packageFromBrowserFiles } from "./packageDrop";

function file(path: string): File {
  const name = path.split("/").pop() ?? path;
  const result = new File(["x"], name);
  Object.defineProperty(result, "webkitRelativePath", { value: path });
  return result;
}

describe("packageFromBrowserFiles", () => {
  it("keeps files inside the dropped folder and drops the folder name from each path", () => {
    const pkg = packageFromBrowserFiles([
      file("Acme_PKG/video/master.mov"),
      file("Acme_PKG/subs/en.srt"),
      file("Acme_PKG/.DS_Store"),
      file("Acme_PKG/__MACOSX/junk"),
    ]);
    expect(pkg?.packageName).toBe("Acme_PKG");
    expect(pkg?.files.map((item) => item.relativePath)).toEqual([
      "video/master.mov",
      "subs/en.srt",
    ]);
  });

  it("returns null for loose files", () => {
    expect(packageFromBrowserFiles([file("master.mov")])).toBeNull();
  });

  it("treats macOS junk as noise", () => {
    expect(isPackageNoise("video/._master.mov")).toBe(true);
    expect(isPackageNoise("video/thumbs.db")).toBe(true);
    expect(isPackageNoise("video/master.mov")).toBe(false);
  });
});
