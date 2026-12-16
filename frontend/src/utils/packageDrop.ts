export interface PackageFile {
  file: File;
  relativePath: string;
}

export interface DroppedPackage {
  packageName: string;
  files: PackageFile[];
}

const NOISE_NAMES = new Set([".ds_store", "thumbs.db"]);

export function isPackageNoise(relativePath: string): boolean {
  return relativePath.split("/").some((part) => {
    const lower = part.toLowerCase();
    return NOISE_NAMES.has(lower) || lower === "__macosx" || part.startsWith(".");
  });
}

export function packageFromBrowserFiles(files: File[]): DroppedPackage | null {
  const rooted = files.filter((file) => file.webkitRelativePath.includes("/"));
  if (!rooted.length) return null;
  const packageName = rooted[0].webkitRelativePath.split("/")[0] || "package";
  const sameRoot = rooted.filter(
    (file) => file.webkitRelativePath.split("/")[0] === packageName
  );
  const mapped = sameRoot
    .map((file) => ({
      file,
      relativePath: file.webkitRelativePath.split("/").slice(1).join("/"),
    }))
    .filter((item) => item.relativePath && !isPackageNoise(item.relativePath));
  if (!mapped.length) return null;
  return { packageName, files: mapped };
}

interface ReadableDirectory {
  isFile: boolean;
  isDirectory: boolean;
  name: string;
  file?: (success: (file: File) => void, error: (reason: DOMException) => void) => void;
  createReader?: () => { readEntries: DirectoryReader["readEntries"] };
}

interface DirectoryReader {
  readEntries: (
    success: (entries: ReadableDirectory[]) => void,
    error: (reason: DOMException) => void
  ) => void;
}

function readAll(reader: DirectoryReader): Promise<ReadableDirectory[]> {
  return new Promise((resolve, reject) => {
    const all: ReadableDirectory[] = [];
    const pull = () => {
      reader.readEntries((batch) => {
        if (!batch.length) {
          resolve(all);
          return;
        }
        all.push(...batch);
        pull();
      }, reject);
    };
    pull();
  });
}

function fileFromEntry(entry: ReadableDirectory): Promise<File> {
  return new Promise((resolve, reject) => {
    if (!entry.file) {
      reject(new Error("Folder entry is not a file."));
      return;
    }
    entry.file(resolve, reject);
  });
}

async function filesUnder(
  entry: ReadableDirectory,
  prefix: string
): Promise<PackageFile[]> {
  if (entry.isFile) {
    const file = await fileFromEntry(entry);
    const relativePath = prefix ? `${prefix}/${file.name}` : file.name;
    return isPackageNoise(relativePath) ? [] : [{ file, relativePath }];
  }
  if (!entry.isDirectory || !entry.createReader) return [];
  const children = await readAll(entry.createReader());
  const nextPrefix = prefix ? `${prefix}/${entry.name}` : entry.name;
  const nested = await Promise.all(children.map((child) => filesUnder(child, nextPrefix)));
  return nested.flat();
}

export async function packagesFromDataTransfer(
  dataTransfer: DataTransfer
): Promise<DroppedPackage[]> {
  const items = Array.from(dataTransfer.items ?? []);
  const entries = items
    .map((item) => item.webkitGetAsEntry?.() as ReadableDirectory | null)
    .filter((entry): entry is ReadableDirectory => Boolean(entry));
  const directories = entries.filter((entry) => entry.isDirectory);
  if (!directories.length) return [];
  const packages = await Promise.all(
    directories.map(async (directory) => {
      const children = directory.createReader ? await readAll(directory.createReader()) : [];
      const groups = await Promise.all(children.map((child) => filesUnder(child, "")));
      return {
        packageName: directory.name || "package",
        files: groups.flat(),
      };
    })
  );
  return packages;
}
